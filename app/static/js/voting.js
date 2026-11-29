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
  document.querySelectorAll('a[href="#new-opportunity"]').forEach(link => {
    link.addEventListener('click', event => {
      event.preventDefault();
      reveal(document.getElementById('new-opportunity'), 'input[name="company_name"]');
    });
  });
  document.querySelectorAll('a[href="#new-proposal"]').forEach(link => {
    link.addEventListener('click', event => {
      event.preventDefault();
      reveal(composer, 'select[name="analysis_id"]');
      if (link.dataset.selectAnalysis) {
        document.getElementById('proposal-analysis').value = link.dataset.selectAnalysis;
      }
    });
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

  setInterval(refresh, 30000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refresh();
  });
})();
