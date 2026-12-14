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

  if (!list.dataset.liveUrl) return;  // the detail page has no live list
  setInterval(refresh, 30000);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) refresh();
  });
})();
