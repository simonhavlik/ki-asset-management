(function () {
  'use strict';

  const composer = document.getElementById('new-proposal');
  // The forms sit below the list: open, scroll to and focus them explicitly.
  function reveal(box, field) {
    if (!box) return;
    box.open = true;
    box.scrollIntoView({behavior: 'smooth', block: 'start'});
    const input = box.querySelector(field);
    if (input) input.focus({preventScroll: true});
  }
  const stockInput = composer && composer.querySelector('input[name="stock"]');
  const screener = document.querySelector('[data-screener]');
  const screenToggle = document.querySelector('[data-watchlist-toggle]');
  function fillStock(name) {
    reveal(composer, 'input[name="stock"]');
    if (stockInput && name) stockInput.value = name;
    if (screener && name) { screener.hidden = true; screenToggle.setAttribute('aria-expanded', 'false'); }
  }
  document.querySelectorAll('a[href="#new-proposal"]').forEach(link => {
    link.addEventListener('click', event => {
      event.preventDefault();
      fillStock(link.dataset.fillStock);
    });
  });

  // Screener: watchlist stocks by stored metrics; a row fills the composer.
  if (screener && screenToggle) {
    screenToggle.addEventListener('click', () => {
      screener.hidden = !screener.hidden;
      screenToggle.setAttribute('aria-expanded', String(!screener.hidden));
      if (!screener.hidden) screener.querySelector('[data-screen-filter]').focus();
    });
    const body = screener.querySelector('tbody');
    const filter = screener.querySelector('[data-screen-filter]');
    const sector = screener.querySelector('[data-screen-sector]');
    const held = screener.querySelector('[data-screen-portfolio]');
    function applyFilter() {
      const q = filter.value.trim().toLowerCase();
      body.querySelectorAll('tr[data-name]').forEach(row => {
        row.hidden = Boolean((q && !row.dataset.name.includes(q)) || (sector.value && row.dataset.sector !== sector.value)
          || (held.checked && row.dataset.held === '1'));
      });
    }
    [filter, sector, held].forEach(el => el.addEventListener('input', applyFilter));
    held.addEventListener('change', applyFilter);
    screener.querySelectorAll('[data-sort]').forEach(button => {
      button.addEventListener('click', () => {
        const th = button.closest('th');
        const index = th.cellIndex;
        // First click shows the "better" end first (low P/E, high growth).
        const first = button.dataset.better === 'high' ? 'descending' : 'ascending';
        const next = th.getAttribute('aria-sort') === first ? (first === 'ascending' ? 'descending' : 'ascending') : first;
        screener.querySelectorAll('th[aria-sort]').forEach(h => h.removeAttribute('aria-sort'));
        th.setAttribute('aria-sort', next);
        const dir = next === 'ascending' ? 1 : -1;
        const rows = Array.from(body.querySelectorAll('tr[data-name]'));
        const value = row => {
          const cell = row.cells[index];
          if (index < 2) return cell.textContent.trim().toLowerCase();
          return cell.dataset.v === '' ? null : Number(cell.dataset.v);
        };
        rows.sort((a, b) => {
          const x = value(a), y = value(b);
          if (x === null || x === '') return 1;   // missing data always last
          if (y === null || y === '') return -1;
          return (x > y ? 1 : x < y ? -1 : 0) * dir;
        });
        rows.forEach(row => body.append(row));
      });
    });
    body.addEventListener('click', event => {
      const row = event.target.closest('tr[data-fill-stock]');
      if (row) fillStock(row.dataset.fillStock);
    });
    body.addEventListener('keydown', event => {
      const row = event.target.closest('tr[data-fill-stock]');
      if (row && (event.key === 'Enter' || event.key === ' ')) { event.preventDefault(); fillStock(row.dataset.fillStock); }
    });
  }

  // Share: the phone's own share sheet when there is one, else the menu of links.
  document.addEventListener('click', async event => {
    const summary = event.target.closest('[data-share] > summary');
    if (summary) {
      const box = summary.parentElement;
      const coarse = window.matchMedia && window.matchMedia('(pointer: coarse)').matches;
      if (navigator.share && coarse && !box.open) {
        event.preventDefault();
        try {
          await navigator.share({title: box.dataset.shareTitle, text: box.dataset.shareText, url: box.dataset.shareUrl});
        } catch (error) { /* cancelled */ }
        return;
      }
      document.querySelectorAll('[data-share][open]').forEach(other => { if (other !== box) other.open = false; });
      return;
    }
    // Messenger has no share URL without a Facebook app id: on a phone hand the link to
    // the app, on a computer copy the message and open messenger.com to paste it.
    const messenger = event.target.closest('[data-messenger]');
    if (messenger) {
      const coarse = window.matchMedia && window.matchMedia('(pointer: coarse)').matches;
      if (coarse) { event.preventDefault(); window.location.href = messenger.dataset.messengerApp; return; }
      try { await navigator.clipboard.writeText(messenger.dataset.messenger); } catch (error) { /* still open it */ }
      const lang = window.LANG;
      const note = messenger.closest('.ballot-share-menu').querySelector('[data-share-note]');
      if (note) {
        note.textContent = (lang && lang.texts[lang.current]['voting.messenger_pasted']) || 'Copied. Paste it into the chat.';
        note.hidden = false;
      }
      return;  // the link itself opens messenger.com in a new tab
    }
    const copy = event.target.closest('[data-copy-link]');
    if (copy) {
      try {
        await navigator.clipboard.writeText(copy.dataset.copyLink);
        const lang = window.LANG;
        copy.querySelector('span').textContent = (lang && lang.texts[lang.current]['voting.copied']) || 'Copied';
      } catch (error) {
        window.prompt('', copy.dataset.copyLink);
      }
      return;
    }
    if (!event.target.closest('[data-share]')) {
      document.querySelectorAll('[data-share][open]').forEach(box => { box.open = false; });
    }
  });

  const sortDate = document.querySelector('[data-sort-analysis-date]');
  if (sortDate) {
    sortDate.addEventListener('click', () => {
      const heading = sortDate.closest('th');
      const body = heading.closest('table').tBodies[0];
      const descending = heading.getAttribute('aria-sort') !== 'descending';
      const rows = Array.from(body.rows, row => ({
        row,
        date: row.querySelector('time[datetime]')?.dateTime,
      })).filter(entry => entry.date);
      if (!rows.length) return;
      const direction = descending ? -1 : 1;
      rows.sort((a, b) => a.date.localeCompare(b.date) * direction);
      heading.setAttribute('aria-sort', descending ? 'descending' : 'ascending');
      rows.forEach(({row}) => body.append(row));
    });
  }

  // Destructive forms ask first, in the page language.
  document.addEventListener('submit', event => {
    const form = event.target.closest('form[data-confirm]');
    if (!form) return;
    const lang = window.LANG;
    const text = (lang && lang.texts[lang.current][form.dataset.confirm]) || form.dataset.confirmText;
    if (!window.confirm(text)) event.preventDefault();
  });

  // Comments post in place, so the page keeps its scroll position and other drafts.
  document.addEventListener('submit', async event => {
    const form = event.target.closest('form[data-comment-form]');
    if (!form || event.defaultPrevented) return;
    event.preventDefault();
    const thread = form.closest('[data-comments]');
    const adding = form.classList.contains('comment-add');
    if (thread.dataset.busy) return;
    thread.dataset.busy = '1';
    try {
      const response = await fetch(form.action, {method: 'POST', body: new FormData(form),
        credentials: 'same-origin', headers: {'X-Requested-With': 'fetch'}});
      // A followed redirect means the session ended; keep the draft.
      if (!response.ok || response.redirected) throw new Error('HTTP ' + response.status);
      const box = document.createElement('div');
      box.innerHTML = await response.text();
      const fresh = box.querySelector('[data-comments]');
      const older = fresh.querySelector('.comment-older');
      if (older) older.open = Boolean(thread.querySelector('.comment-older[open]'));
      // A half-written comment survives deleting another one.
      if (!adding) fresh.querySelector('.comment-add [name="body"]').value = thread.querySelector('.comment-add [name="body"]').value;
      thread.replaceWith(fresh);
      if (window.LANG) window.LANG.apply();
      if (adding) fresh.querySelector('.comment-add [name="body"]').focus({preventScroll: true});
    } catch (error) {
      delete thread.dataset.busy;
      thread.querySelector('.comment-error').hidden = false;
    }
  });

  const list = document.querySelector('[data-ballot-list]');
  if (!list) return;

  list.addEventListener('click', event => {
    const toggle = event.target.closest('[data-edit-toggle]');
    if (toggle) {
      const editor = document.getElementById(toggle.getAttribute('aria-controls'));
      editor.hidden = !editor.hidden;
      toggle.setAttribute('aria-expanded', String(!editor.hidden));
      if (!editor.hidden) editor.elements.rationale.focus();
      return;
    }
    const cancel = event.target.closest('[data-edit-cancel]');
    if (cancel) {
      const editor = cancel.form;
      const button = editor.closest('[data-proposal]').querySelector('[data-edit-toggle]');
      editor.reset();
      editor.hidden = true;
      button.setAttribute('aria-expanded', 'false');
      button.focus();
    }
  });

  function isInteracting() {
    // An unsent comment or an open thread must not be wiped by the refresh.
    return document.hidden || list.contains(document.activeElement)
      || list.querySelector('[data-edit-toggle][aria-expanded="true"], details[open]')
      || Array.from(list.querySelectorAll('.comment-add [name="body"]')).some(input => input.value);
  }

  let busy = false;
  async function refresh() {
    if (busy || isInteracting()) return;
    busy = true;
    try {
      const response = await fetch(list.dataset.liveUrl, {credentials: 'same-origin', cache: 'no-store'});
      if (!response.ok) throw new Error('HTTP ' + response.status);
      const data = await response.json();
      if (isInteracting()) return;
      list.innerHTML = data.html;
      document.querySelector('[data-proposal-total]').textContent = data.total;
      const next = document.querySelector('[data-next-page]');
      if (next) next.hidden = data.total <= Number(list.dataset.page) * 25;
      if (window.LANG) window.LANG.apply();
      document.querySelector('[data-live-state]').textContent = '';
    } catch (error) {
      const lang = window.LANG;
      document.querySelector('[data-live-state]').textContent = lang
        ? lang.texts[lang.current]['voting.refresh_error']
        : 'Automatic refresh unavailable; reload the page.';
    } finally {
      busy = false;
    }
  }

  if (!list.dataset.liveUrl) {
    // Continue to detail / share scripts below.
  } else {
    setInterval(refresh, 30000);
    document.addEventListener('visibilitychange', () => {
      if (!document.hidden) refresh();
    });
  }
})();

/* 2027-01-02: Past stocks filter, Meet extension token, smart screenshot dropzone & shareable voting */
(function () {
  'use strict';

  function t(key, fallback) {
    const lang = window.LANG;
    return (lang && lang.texts && lang.texts[lang.current] && lang.texts[lang.current][key]) || fallback;
  }

  // Open Meet extension panel button
  const extBtn = document.querySelector('[data-ext-modal-open]');
  const extPanel = document.getElementById('meet-extension-panel');
  if (extBtn && extPanel) {
    extBtn.addEventListener('click', () => {
      extPanel.open = true;
      extPanel.scrollIntoView({behavior: 'smooth', block: 'center'});
    });
  }

  // Generate & copy Meet extension bearer token
  const genBtn = document.querySelector('[data-gen-ext-token]');
  if (genBtn) {
    genBtn.addEventListener('click', async () => {
      genBtn.disabled = true;
      try {
        const fd = new FormData();
        fd.append('csrf_token', genBtn.dataset.csrf || '');
        const r = await fetch(genBtn.dataset.url, {method: 'POST', body: fd, credentials: 'same-origin'});
        if (!r.ok) throw new Error('HTTP ' + r.status);
        const data = await r.json();
        const box = document.querySelector('[data-ext-token-box]');
        const code = document.querySelector('[data-ext-token-val]');
        if (box && code) {
          code.textContent = data.token;
          box.hidden = false;
        }
        try { await navigator.clipboard.writeText(data.token); } catch (e) {}
      } catch (e) {
        window.alert('Could not generate token: ' + e.message);
      } finally {
        genBtn.disabled = false;
      }
    });
  }
  const copyTok = document.querySelector('[data-copy-token]');
  if (copyTok) {
    copyTok.addEventListener('click', async () => {
      const code = document.querySelector('[data-ext-token-val]');
      if (!code || !code.textContent) return;
      try {
        await navigator.clipboard.writeText(code.textContent);
        copyTok.textContent = t('voting.copied', 'Copied');
      } catch (e) {
        window.prompt('', code.textContent);
      }
    });
  }

  // Past stocks filter on /voting/approved
  const pastFilter = document.querySelector('[data-past-filter]');
  const pastTable = document.querySelector('[data-past-table]');
  if (pastFilter && pastTable) {
    pastFilter.addEventListener('input', () => {
      const q = pastFilter.value.trim().toLowerCase();
      pastTable.querySelectorAll('tr[data-past-row]').forEach(row => {
        row.hidden = Boolean(q && !row.dataset.pastRow.includes(q));
      });
    });
  }

  // Smart screenshot dropzone (drag & drop, browse, AND Cmd/Ctrl+V paste, non-blocking poll)
  const ssForm = document.querySelector('[data-screenshot-form]');
  if (ssForm) {
    let mode = 'auto';
    let autoFiles = [];
    const dropzone = ssForm.querySelector('[data-dropzone]');
    const autoInput = ssForm.querySelector('[data-ss-input="auto"]');
    const autoList = ssForm.querySelector('[data-ss-file-list="auto"]');
    const statusEl = ssForm.querySelector('[data-ss-status]');
    const submitBtn = ssForm.querySelector('[data-ss-submit]');

    function renderAutoList() {
      if (!autoList) return;
      autoList.textContent = autoFiles.length
        ? `${autoFiles.length} screenshot(s): ${autoFiles.map(f => f.name).join(', ')}`
        : '';
    }

    function addAutoFiles(fileList) {
      for (const f of Array.from(fileList || [])) {
        if (f && f.type && f.type.startsWith('image/')) autoFiles.push(f);
      }
      renderAutoList();
    }

    document.querySelectorAll('[data-ss-mode]').forEach(btn => {
      btn.addEventListener('click', () => {
        mode = btn.dataset.ssMode;
        document.querySelectorAll('[data-ss-mode]').forEach(b => b.classList.toggle('active', b === btn));
        ssForm.querySelectorAll('[data-ss-panel]').forEach(p => { p.hidden = p.dataset.ssPanel !== mode; });
      });
    });

    if (dropzone && autoInput) {
      dropzone.addEventListener('click', () => autoInput.click());
      dropzone.addEventListener('keydown', e => {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); autoInput.click(); }
      });
      autoInput.addEventListener('change', () => addAutoFiles(autoInput.files));
      ['dragenter', 'dragover'].forEach(ev => dropzone.addEventListener(ev, e => {
        e.preventDefault();
        dropzone.classList.add('is-over');
      }));
      ['dragleave', 'drop'].forEach(ev => dropzone.addEventListener(ev, e => {
        e.preventDefault();
        dropzone.classList.remove('is-over');
      }));
      dropzone.addEventListener('drop', e => addAutoFiles(e.dataTransfer.files));
    }

    // Paste screenshots anywhere on the detail page directly into the auto dropzone
    document.addEventListener('paste', e => {
      if (!e.clipboardData || !e.clipboardData.items) return;
      const activeTag = (document.activeElement && document.activeElement.tagName) || '';
      if (['INPUT', 'TEXTAREA'].includes(activeTag)) return;
      const imgs = [];
      for (const item of Array.from(e.clipboardData.items)) {
        if (item.type && item.type.startsWith('image/')) {
          const blob = item.getAsFile();
          if (blob) {
            const stamp = new Date().toISOString().replace(/[:.]/g, '-').slice(0, 19);
            imgs.push(new File([blob], `pasted-${stamp}-${imgs.length + 1}.png`, {type: blob.type}));
          }
        }
      }
      if (imgs.length) {
        addAutoFiles(imgs);
        if (statusEl) {
          statusEl.classList.remove('is-error');
          statusEl.textContent = `${imgs.length} pasted — click Analyze screenshots.`;
        }
      }
    });

    async function pollBatch(batchId) {
      for (let attempt = 0; attempt < 90; attempt++) {
        await new Promise(r => setTimeout(r, 1500));
        try {
          const r = await fetch(`/voting/batches/${batchId}`, {credentials: 'same-origin', cache: 'no-store'});
          if (!r.ok) continue;
          const data = await r.json();
          if (data.status === 'completed') {
            if (statusEl) {
              statusEl.classList.remove('is-error');
              statusEl.textContent = t('voting.ss_done', 'Done — refreshing results…');
            }
            window.location.reload();
            return;
          }
          if (data.status === 'error') {
            if (statusEl) {
              statusEl.classList.add('is-error');
              statusEl.textContent = 'Screenshot analysis error: ' + (data.error_message || 'Unknown error');
            }
            return;
          }
        } catch (err) { /* keep polling */ }
      }
    }

    // Resume polling if a batch is already running
    const running = document.querySelector('[data-batch-status="processing"]');
    if (running && running.dataset.batchId) {
      if (statusEl) statusEl.textContent = t('voting.ss_running', 'Analyzing screenshots in background…');
      pollBatch(running.dataset.batchId);
    }

    ssForm.addEventListener('submit', async e => {
      e.preventDefault();
      const fd = new FormData();
      const csrf = ssForm.querySelector('input[name="csrf_token"]');
      if (csrf) fd.append('csrf_token', csrf.value);

      let count = 0;
      if (mode === 'auto') {
        for (const f of autoFiles) { fd.append('files', f, f.name); count++; }
      } else {
        for (const name of ['files_buy', 'files_watchlist', 'files_not_interested']) {
          const inp = ssForm.querySelector(`input[name="${name}"]`);
          if (inp && inp.files) {
            for (const f of Array.from(inp.files)) { fd.append(name, f, f.name); count++; }
          }
        }
      }
      if (!count) {
        if (statusEl) {
          statusEl.classList.add('is-error');
          statusEl.textContent = t('voting.ss_empty', 'Drop, browse, or paste at least one screenshot first.');
        }
        return;
      }

      if (submitBtn) submitBtn.disabled = true;
      if (statusEl) {
        statusEl.classList.remove('is-error');
        statusEl.textContent = t('voting.ss_uploading', 'Uploading screenshots…');
      }
      try {
        const r = await fetch(ssForm.action, {method: 'POST', body: fd, credentials: 'same-origin'});
        const data = await r.json();
        if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));
        autoFiles = [];
        renderAutoList();
        ssForm.reset();
        if (data.status === 'completed') {
          window.location.reload();
        } else {
          if (statusEl) statusEl.textContent = t('voting.ss_running', 'Analyzing screenshots in background — results will fill in automatically…');
          pollBatch(data.batch_id);
        }
      } catch (err) {
        if (statusEl) {
          statusEl.classList.add('is-error');
          statusEl.textContent = 'Error: ' + err.message;
        }
      } finally {
        if (submitBtn) submitBtn.disabled = false;
      }
    });
  }

  // Frictionless shareable voting page (/voting/s/<token>)
  const shareRoot = document.querySelector('[data-share-ballot]');
  if (shareRoot) {
    const STORAGE_KEY = 'kiam_share_member_v1';
    const loggedIn = shareRoot.dataset.loggedIn === '1';
    const voteUrl = shareRoot.dataset.voteUrl;
    const stateUrl = shareRoot.dataset.stateUrl;
    const csrf = shareRoot.dataset.csrf || '';

    const form = shareRoot.querySelector('[data-share-form]');
    const idInput = shareRoot.querySelector('[data-identity-input]');
    const idField = idInput && idInput.closest('label');
    const remBar = shareRoot.querySelector('[data-remembered-bar]');
    const remName = shareRoot.querySelector('[data-remembered-name]');
    const switchBtn = shareRoot.querySelector('[data-switch-identity]');
    const clarifyBox = shareRoot.querySelector('[data-clarify-box]');
    const clarifyMsg = shareRoot.querySelector('[data-clarify-msg]');
    const clarifyList = shareRoot.querySelector('[data-clarify-list]');
    const allBox = shareRoot.querySelector('[data-all-members-box]');
    const allSelect = shareRoot.querySelector('[data-all-members-select]');
    const pickAllBtn = shareRoot.querySelector('[data-pick-from-all-btn]');
    const guestBtn = shareRoot.querySelector('[data-guest-confirm]');
    const feedback = shareRoot.querySelector('[data-share-feedback]');
    const commentsUl = shareRoot.querySelector('[data-share-comments]');

    let selectedChoice = (shareRoot.querySelector('.share-choice-btn.selected') || {}).dataset?.choice || '';
    let remembered = null;

    if (!loggedIn) {
      try { remembered = JSON.parse(localStorage.getItem(STORAGE_KEY) || 'null'); } catch (e) {}
    }

    function applyChoiceUI(choice) {
      selectedChoice = choice || '';
      shareRoot.querySelectorAll('.share-choice-btn').forEach(btn => {
        btn.classList.toggle('selected', btn.dataset.choice === selectedChoice);
      });
      const pill = shareRoot.querySelector('[data-current-choice-pill]');
      const lbl = shareRoot.querySelector('[data-current-choice-label]');
      if (pill && lbl && selectedChoice) {
        lbl.textContent = selectedChoice.replace('_', ' ');
        pill.hidden = false;
      }
    }

    function showRemembered() {
      if (loggedIn || !remembered || !remembered.user_id) return;
      if (idField) idField.hidden = true;
      if (remBar && remName) {
        remName.textContent = remembered.member_name || '';
        remBar.hidden = false;
      }
      // Pull their current vote (e.g. captured from Google Meet!) so they can see & change it!
      fetch(`${stateUrl}?user_id=${encodeURIComponent(remembered.user_id)}`, {cache: 'no-store'})
        .then(r => r.ok ? r.json() : null)
        .then(data => {
          if (!data) return;
          updateCounts(data.counts);
          if (data.my_choice && ['buy', 'watchlist', 'not_interested'].includes(data.my_choice)) {
            applyChoiceUI(data.my_choice);
          }
        })
        .catch(() => {});
    }

    function updateCounts(counts) {
      if (!counts) return;
      for (const k of ['buy', 'watchlist', 'not_interested', 'neutral']) {
        const el = shareRoot.querySelector(`[data-count="${k}"]`);
        if (el && counts[k] !== undefined) el.textContent = counts[k];
      }
      const nbox = shareRoot.querySelector('[data-neutral-box]');
      if (nbox && counts.neutral > 0) nbox.hidden = false;
    }

    async function refreshComments() {
      try {
        const r = await fetch(stateUrl, {cache: 'no-store'});
        if (!r.ok) return;
        const data = await r.json();
        updateCounts(data.counts);
        if (commentsUl && Array.isArray(data.comments)) {
          commentsUl.innerHTML = data.comments.length
            ? data.comments.map(c => `<li><strong>${escapeHtml(c.author)}</strong> <time>${escapeHtml(c.created_local)}</time> <span>${escapeHtml(c.body)}</span></li>`).join('')
            : `<li class="voter-empty">${escapeHtml(t('voting.no_comments', 'No comments yet.'))}</li>`;
        }
      } catch (e) {}
    }

    function escapeHtml(s) {
      return String(s || '').replace(/[&<>"']/g, m => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[m]));
    }

    if (switchBtn) {
      switchBtn.addEventListener('click', () => {
        remembered = null;
        try { localStorage.removeItem(STORAGE_KEY); } catch (e) {}
        if (remBar) remBar.hidden = true;
        if (idField) idField.hidden = false;
        if (idInput) { idInput.value = ''; idInput.focus(); }
      });
    }

    shareRoot.querySelectorAll('.share-choice-btn').forEach(btn => {
      btn.addEventListener('click', () => applyChoiceUI(btn.dataset.choice));
    });

    async function submitVote(extra) {
      if (!form) return;
      const comment = (form.querySelector('textarea[name="comment"]')?.value || '').trim();
      const identity = (idInput?.value || '').trim();
      const payload = Object.assign({
        choice: selectedChoice,
        comment,
        identity,
        selected_user_id: remembered ? remembered.user_id : null,
      }, extra || {});

      if (!payload.choice && !payload.comment) {
        if (feedback) { feedback.classList.add('is-error'); feedback.textContent = t('voting.share_pick_first', 'Select Buy, Watchlist, or Not interested first.'); }
        return;
      }
      if (!loggedIn && !payload.selected_user_id && !payload.identity) {
        if (feedback) { feedback.classList.add('is-error'); feedback.textContent = t('voting.share_need_name', 'Enter your name or KI email.'); }
        if (idInput) idInput.focus();
        return;
      }

      if (feedback) { feedback.classList.remove('is-error'); feedback.textContent = t('voting.saving', 'Saving…'); }
      try {
        const r = await fetch(voteUrl, {
          method: 'POST',
          headers: {'Content-Type': 'application/json', 'X-CSRFToken': csrf},
          credentials: 'same-origin',
          body: JSON.stringify(payload),
        });
        const data = await r.json();
        if (!r.ok) throw new Error(data.error || ('HTTP ' + r.status));

        if (data.status === 'clarify') {
          if (feedback) feedback.textContent = '';
          if (clarifyBox && clarifyMsg && clarifyList) {
            clarifyMsg.textContent = data.message || 'Which KI member are you?';
            clarifyList.innerHTML = '';
            (data.candidates || []).forEach(c => {
              const b = document.createElement('button');
              b.type = 'button';
              b.className = 'share-cand-btn';
              b.textContent = `${c.full_name} (${c.masked_email})`;
              b.addEventListener('click', () => {
                clarifyBox.hidden = true;
                submitVote({selected_user_id: c.user_id});
              });
              clarifyList.appendChild(b);
            });
            if (allBox) allBox.hidden = false;
            if (guestBtn) guestBtn.hidden = !data.allow_guest;
            clarifyBox.hidden = false;
          }
          return;
        }

        if (clarifyBox) clarifyBox.hidden = true;
        if (data.user_id && !loggedIn) {
          remembered = {user_id: data.user_id, member_name: data.member_name};
          try { localStorage.setItem(STORAGE_KEY, JSON.stringify(remembered)); } catch (e) {}
          showRemembered();
        }
        updateCounts(data.counts);
        if (data.choice) applyChoiceUI(data.choice);
        const ta = form.querySelector('textarea[name="comment"]');
        if (ta && comment) { ta.value = ''; refreshComments(); }
        if (feedback) {
          feedback.classList.remove('is-error');
          feedback.textContent = data.status === 'saved_unassigned'
            ? t('voting.saved_unassigned', 'Vote recorded! AI will link your profile automatically.')
            : t('voting.voted', 'Vote saved.');
        }
      } catch (err) {
        if (feedback) { feedback.classList.add('is-error'); feedback.textContent = err.message; }
      }
    }

    if (form) {
      form.addEventListener('submit', e => { e.preventDefault(); submitVote(); });
    }
    if (pickAllBtn && allSelect) {
      pickAllBtn.addEventListener('click', () => {
        if (!allSelect.value) return;
        if (clarifyBox) clarifyBox.hidden = true;
        submitVote({selected_user_id: Number(allSelect.value)});
      });
    }
    if (guestBtn) {
      guestBtn.addEventListener('click', () => {
        if (clarifyBox) clarifyBox.hidden = true;
        submitVote({confirm_guest: true});
      });
    }
    showRemembered();
  }
})();
