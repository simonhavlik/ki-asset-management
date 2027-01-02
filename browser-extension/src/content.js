/* KI AM Meet Voter — Chrome & Firefox (Zen) Google Meet content script.
 * Fast local roster matching, 3 clear non-overlapping rounds (Buy / Watchlist / Not interested),
 * Recalculate per round, Neutral tracking for non-voters, and inline during-meeting fix/flag.
 */
(function () {
  'use strict';
  if (window.__KIAM_MEET_VOTER_LOADED__) return;
  window.__KIAM_MEET_VOTER_LOADED__ = true;

  const ext = typeof browser !== 'undefined' ? browser : chrome;

  // --- Czech/common nickname canonicalizer & Meet name cleaner ---
  const NICKNAMES = {
    honza: 'jan', jenda: 'jan', kuba: 'jakub', ondra: 'ondrej', tom: 'tomas',
    misa: 'michal', bara: 'barbora', barca: 'barbora', vojta: 'vojtech',
    pepa: 'josef', fanda: 'frantisek', franta: 'frantisek', vita: 'vitezslav',
    jirka: 'jiri', maty: 'matyas', dan: 'daniel', sam: 'samuel',
    julie: 'yuliia', yulia: 'yuliia', peta: 'petr', katka: 'katerina',
    terka: 'tereza', anicka: 'anna', domca: 'dominik', stepa: 'stepan',
    anastasiia: 'anastasia', amalka: 'amelie', max: 'maxim',
  };
  const NOISE_RE = /\(\s*(you|vy|presentation|prezentace|presenting|prezentuje|your presentation|vaše prezentace|host|guest)\s*\)|\b(meeting host|organizátor schůzky)\b/gi;

  function stripDiacritics(s) {
    return String(s || '').normalize('NFKD').replace(/[\u0300-\u036f]/g, '');
  }
  function cleanName(raw) {
    const firstLine = String(raw || '').split('\n')[0];
    return firstLine.replace(NOISE_RE, ' ').replace(/\s+/g, ' ').replace(/^[\s,\-–—|·]+|[\s,\-–—|·]+$/g, '');
  }
  function normName(raw) {
    return (stripDiacritics(cleanName(raw)).toLowerCase().match(/[a-z]+/g) || []).join(' ');
  }
  function canonTokens(raw) {
    return (stripDiacritics(cleanName(raw)).toLowerCase().match(/[a-z]+/g) || []).map((t) => NICKNAMES[t] || t);
  }
  function escHtml(s) {
    return String(s || '').replace(/[&<>"']/g, (m) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[m]));
  }

  // --- Extension State ---
  const state = {
    open: false,
    roster: [],
    activeVotes: [],
    featured: [],
    pastAnalyses: [],
    selectedVoteId: null,
    rounds: { buy: [], watchlist: [], not_interested: [] },
    attendees: [],
    overrides: [],
    serverBreakdown: null,
    localMatches: {}, // personKey -> { user_id, full_name, confident, flagged }
    status: '',
    statusErr: false,
    syncing: false,
    activeTab: 'rounds', // 'rounds' | 'roster'
  };

  function api(method, path, body) {
    return new Promise((resolve) => {
      ext.runtime.sendMessage({ type: 'kiam_api', method, path, body }, (res) => {
        resolve(res || { ok: false, error: 'Extension background unavailable' });
      });
    });
  }

  // --- Fast Local Roster Matching (<2ms) ---
  function matchLocal(rawName, rawEmail) {
    const email = String(rawEmail || '').trim().toLowerCase();
    const norm = normName(rawName);
    if (!email && !norm) return null;

    if (email) {
      const hit = state.roster.find((m) => (m.email || '').toLowerCase() === email);
      if (hit) return { user_id: hit.user_id, full_name: hit.full_name, confident: true };
    }
    if (!norm) return null;

    // Exact normalized full name or known alias
    const exact = state.roster.filter((m) => {
      if (normName(m.full_name) === norm) return true;
      return (m.aliases || []).some((a) => normName(a) === norm);
    });
    if (exact.length === 1) return { user_id: exact[0].user_id, full_name: exact[0].full_name, confident: true };

    // Order-independent + Czech nickname token match
    const qTok = canonTokens(norm).sort().join(' ');
    if (qTok.includes(' ')) {
      const canon = state.roster.filter((m) => {
        if (canonTokens(m.full_name).sort().join(' ') === qTok) return true;
        return (m.aliases || []).some((a) => canonTokens(a).sort().join(' ') === qTok);
      });
      if (canon.length === 1) return { user_id: canon[0].user_id, full_name: canon[0].full_name, confident: true };
    }
    return null;
  }

  function personKey(p) {
    const em = String(p.email || '').trim().toLowerCase();
    return em || normName(p.name) || String(p.name || '').toLowerCase();
  }

  // --- Ultra-Robust Google Meet DOM Scanner (EN + CS, People sidebar + Video Tiles) ---
  function findPeopleButton() {
    const buttons = Array.from(document.querySelectorAll('button[aria-label], button[data-tooltip-id]'));
    return buttons.find((b) => {
      const lbl = (b.getAttribute('aria-label') || b.textContent || '').toLowerCase();
      return (
        /show everyone|people|participants|zobrazit všechny|lidé|účastníci/.test(lbl) &&
        !/hide|close|zavřít|skrýt|pin|mute|mikrofon/.test(lbl)
      );
    }) || null;
  }

  function isPeoplePanelOpen() {
    return Boolean(findPeopleListRoot());
  }

  function findPeopleListRoot() {
    const lists = Array.from(document.querySelectorAll('[role="list"]'));
    for (const list of lists) {
      const lbl = (list.getAttribute('aria-label') || '').toLowerCase();
      if (/participant|people|in call|účastn|lidé|v hovoru|contributors|přispěvat/.test(lbl)) {
        return list;
      }
      if (list.querySelector('[role="listitem"][data-participant-id]')) {
        return list;
      }
    }
    // Fallback: side panel with multiple participant listitems
    for (const list of lists) {
      const items = list.querySelectorAll('[role="listitem"]');
      if (items.length >= 1 && list.closest('aside, [role="complementary"], [data-panel-id]')) {
        return list;
      }
    }
    return null;
  }

  function hasRaisedHandSignal(el) {
    if (!el) return false;
    if (el.getAttribute('data-is-raised-hand') === 'true') return true;
    // Check icon ligatures & aria labels inside the row/tile
    const nodes = el.querySelectorAll('[aria-label], [title], i, span');
    for (const n of nodes) {
      const lbl = ((n.getAttribute('aria-label') || '') + ' ' + (n.getAttribute('title') || '')).toLowerCase();
      if (/raised hand|lower hand|hand raised|zvednut|spustit ruku|hlásí se/.test(lbl)) {
        return true;
      }
      const txt = (n.childNodes.length === 1 && n.childNodes[0].nodeType === 3) ? n.textContent.trim().toLowerCase() : '';
      if (txt === 'front_hand' || txt === 'back_hand' || txt === 'pan_tool' || txt === 'waving_hand') {
        return true;
      }
    }
    return false;
  }

  function extractEmailFromEl(el) {
    if (!el) return '';
    const direct = el.getAttribute('data-email') || el.getAttribute('data-participant-email') || '';
    if (direct.includes('@')) return direct.trim().toLowerCase();
    const m = (el.getAttribute('aria-label') || el.textContent || '').match(/[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}/i);
    return m ? m[0].toLowerCase() : '';
  }

  function extractNameFromListItem(item) {
    // Prefer dedicated name spans / aria-label on the listitem
    const aria = item.getAttribute('aria-label') || '';
    const skipWords = /^(more actions|další akce|mute|ztlumit|pin|připnout|lower hand|spustit ruku|remove|odebrat|host|meeting host|organizátor|presenting|prezentuje)$/i;
    const candidates = [];
    item.querySelectorAll('span[jsslot], span:not([aria-hidden="true"]), div[data-self-name]').forEach((n) => {
      if (n.closest('button')) return;
      const t = (n.textContent || '').trim();
      if (!t || t.length < 2 || t.length > 90) return;
      if (skipWords.test(t)) return;
      if (/^(front_hand|back_hand|pan_tool|mic|mic_off|more_vert|push_pin|keep|volume_up)$/i.test(t)) return;
      candidates.push(t);
    });
    const raw = candidates[0] || aria;
    return cleanName(raw);
  }

  function scanMeetDOM() {
    const attendeesMap = new Map(); // key -> { name, email, raised }

    function register(name, email, raised) {
      const cleaned = cleanName(name);
      if (!cleaned && !email) return;
      // Filter out Google Meet UI headings that can sneak into generic lists
      if (/^(in call|v hovoru|contributors|přispěvatelé|raised hands|zvednuté ruce|add people|přidat lidi|search for people|vyhledat lidi)$/i.test(cleaned)) {
        return;
      }
      const p = { name: cleaned, email: (email || '').trim().toLowerCase() };
      const key = personKey(p);
      if (!key) return;
      const prev = attendeesMap.get(key);
      if (prev) {
        if (raised) prev.raised = true;
        if (p.email && !prev.email) prev.email = p.email;
        if (p.name.length > prev.name.length) prev.name = p.name;
      } else {
        attendeesMap.set(key, { name: p.name, email: p.email, raised: Boolean(raised) });
      }
    }

    // 1. Dedicated "Raised hands" / "Zvednuté ruce" section in the People sidebar
    const allLists = Array.from(document.querySelectorAll('[role="list"]'));
    for (const list of allLists) {
      const listLabel = (list.getAttribute('aria-label') || '').toLowerCase();
      const prevHeading = list.previousElementSibling ? (list.previousElementSibling.textContent || '').toLowerCase() : '';
      const isRaisedSection = /raised hand|zvednut|hlásí se/.test(listLabel + ' ' + prevHeading);
      const isParticipantSection = isRaisedSection || /participant|people|in call|účastn|lidé|v hovoru|contributors|přispěvat/.test(listLabel + ' ' + prevHeading) || Boolean(list.querySelector('[data-participant-id]'));
      if (!isParticipantSection) continue;

      list.querySelectorAll('[role="listitem"]').forEach((item) => {
        const name = extractNameFromListItem(item);
        const email = extractEmailFromEl(item);
        const raised = isRaisedSection || hasRaisedHandSignal(item);
        register(name, email, raised);
      });
    }

    // 2. Fallback / supplement: visible video tiles (catches people even if sidebar isn't open)
    document.querySelectorAll('[data-participant-id]').forEach((tile) => {
      if (tile.getAttribute('role') === 'listitem') return;
      const nameNode = tile.querySelector('[data-self-name], [jsname="r4nke"], .zWGUib, .ZjFb7c');
      const name = cleanName((nameNode && nameNode.textContent) || tile.getAttribute('data-self-name') || '');
      const email = extractEmailFromEl(tile);
      const raised = hasRaisedHandSignal(tile);
      if (name) register(name, email, raised);
    });

    const attendees = Array.from(attendeesMap.values());
    const raised = attendees.filter((a) => a.raised);
    return {
      panelOpen: isPeoplePanelOpen(),
      attendees,
      raised,
    };
  }

  async function ensurePeoplePanelAndScan() {
    let snap = scanMeetDOM();
    if (!snap.panelOpen) {
      const btn = findPeopleButton();
      if (btn) {
        btn.click();
        await new Promise((r) => setTimeout(r, 420));
        snap = scanMeetDOM();
      }
    }
    return snap;
  }

  // --- Round Reconciliation (Local Instant Preview + Non-blocking Sync) ---
  function computeEffectiveVotes() {
    const byKey = new Map();
    const overrides = [];

    function put(p, choice, roundNo) {
      const k = personKey(p);
      if (!k) return;
      const localM = state.localMatches[k] || matchLocal(p.name, p.email);
      const entry = {
        key: k,
        name: p.name,
        email: p.email || '',
        choice,
        roundNo,
        user_id: localM ? localM.user_id : null,
        matched_name: localM ? localM.full_name : null,
        flagged: Boolean(localM && localM.flagged),
      };
      const prev = byKey.get(k);
      if (prev) {
        if (choice === 'neutral') return;
        if (prev.choice !== 'neutral' && prev.choice !== choice) {
          overrides.push({ name: entry.matched_name || entry.name, from: prev.choice, to: choice });
          entry.overrode = prev.choice;
        }
        byKey.set(k, entry);
      } else {
        byKey.set(k, entry);
      }
    }

    state.rounds.buy.forEach((p) => put(p, 'buy', 1));
    state.rounds.watchlist.forEach((p) => put(p, 'watchlist', 2));
    state.rounds.not_interested.forEach((p) => put(p, 'not_interested', 3));
    state.attendees.forEach((p) => put(p, 'neutral', 0));

    state.overrides = overrides;
    return Array.from(byKey.values());
  }

  function formatVoterPayload(list) {
    return list.map((p) => {
      const k = personKey(p);
      const m = state.localMatches[k] || matchLocal(p.name, p.email);
      return {
        name: p.name,
        email: p.email || '',
        user_id: (m && !m.flagged) ? m.user_id : null,
        flagged: Boolean(m && m.flagged),
      };
    });
  }

  async function captureRound(roundKey, roundNo, isRecalc) {
    if (!state.selectedVoteId) {
      setStatus('Start or select a stock vote first.', true);
      return;
    }
    setStatus(isRecalc ? `Recalculating round ${roundNo}…` : `Scanning Google Meet hands for round ${roundNo}…`, false);
    const snap = await ensurePeoplePanelAndScan();

    // Merge newly observed attendees into full meeting roster
    const attMap = new Map(state.attendees.map((a) => [personKey(a), a]));
    snap.attendees.forEach((a) => attMap.set(personKey(a), { name: a.name, email: a.email }));
    state.attendees = Array.from(attMap.values());
    state.rounds[roundKey] = snap.raised.map((r) => ({ name: r.name, email: r.email }));

    const effective = computeEffectiveVotes();
    const warnPanel = !snap.panelOpen ? ' (Tip: open Google Meet People sidebar for full list)' : '';
    setStatus(`Captured ${snap.raised.length} hand(s) for ${roundKey.replace('_', ' ')} · syncing…${warnPanel}`, false);
    render();

    // Non-blocking sync to KI AM!
    state.syncing = true;
    const res = await api('POST', `/voting/api/ext/votes/${state.selectedVoteId}/capture`, {
      buy: formatVoterPayload(state.rounds.buy),
      watchlist: formatVoterPayload(state.rounds.watchlist),
      not_interested: formatVoterPayload(state.rounds.not_interested),
      attendees: formatVoterPayload(state.attendees),
      replace_round: isRecalc ? roundNo : null,
    });
    state.syncing = false;
    if (!res.ok) {
      setStatus(`Sync error: ${res.error}`, true);
      render();
      return;
    }
    state.serverBreakdown = res.data.breakdown || null;
    const aiNote = res.data.ai_pending ? ` · AI matching ${res.data.ai_pending} name(s) in background` : '';
    setStatus(`Synced (${res.data.matched} matched${aiNote}).`, false);
    render();
    if (res.data.ai_pending > 0) {
      setTimeout(() => refreshSelectedVote(), 3500);
    }
  }

  async function refreshSelectedVote() {
    if (!state.selectedVoteId) return;
    const res = await api('GET', `/voting/api/ext/votes/${state.selectedVoteId}`);
    if (res.ok && res.data.breakdown) {
      state.serverBreakdown = res.data.breakdown;
      render();
    }
  }

  async function bootstrap(useCacheFirst) {
    if (useCacheFirst) {
      ext.runtime.sendMessage({ type: 'kiam_get_config' }, (cfg) => {
        if (cfg && cfg.cachedBootstrap && cfg.cachedBootstrap.data) {
          applyBootstrapData(cfg.cachedBootstrap.data);
          render();
        }
      });
    }
    const res = await api('GET', '/voting/api/ext/bootstrap');
    if (!res.ok) {
      setStatus(res.error || 'Could not reach KI AM. Check token in extension popup.', true);
      render();
      return;
    }
    applyBootstrapData(res.data);
    setStatus(`Connected · ${state.roster.length} KI members ready.`, false);
    render();
  }

  function applyBootstrapData(data) {
    state.roster = data.roster || [];
    state.activeVotes = data.active_votes || [];
    state.featured = data.featured_analyses || [];
    state.pastAnalyses = data.past_analyses || [];
    if (!state.selectedVoteId && state.activeVotes.length) {
      state.selectedVoteId = state.activeVotes[0].id;
    }
  }

  async function startVoteFromExt(payload) {
    setStatus('Starting vote…', false);
    render();
    const res = await api('POST', '/voting/api/ext/start', payload);
    if (!res.ok) {
      setStatus(res.error || 'Could not start vote.', true);
      render();
      return;
    }
    const vote = res.data.vote;
    state.selectedVoteId = vote.id;
    state.rounds = { buy: [], watchlist: [], not_interested: [] };
    state.overrides = [];
    state.serverBreakdown = res.data.breakdown || null;
    if (!state.activeVotes.some((v) => v.id === vote.id)) {
      state.activeVotes.unshift(vote);
    }
    setStatus(`Vote ready: ${vote.company_name}`, false);
    render();
  }

  async function assignInline(rawName, rawEmail, choice, userId, unassignedId, flagged) {
    if (!state.selectedVoteId) return;
    const key = personKey({ name: rawName, email: rawEmail });
    if (flagged) {
      state.localMatches[key] = { user_id: null, full_name: rawName, flagged: true };
    } else if (userId) {
      const m = state.roster.find((r) => r.user_id === Number(userId));
      state.localMatches[key] = { user_id: Number(userId), full_name: m ? m.full_name : rawName, flagged: false };
    }
    render();
    const res = await api('POST', `/voting/api/ext/votes/${state.selectedVoteId}/assign`, {
      raw_name: rawName,
      raw_email: rawEmail,
      choice,
      user_id: userId ? Number(userId) : null,
      unassigned_id: unassignedId ? Number(unassignedId) : null,
      flagged: Boolean(flagged),
    });
    if (res.ok) {
      if (res.data.roster) state.roster = res.data.roster;
      if (res.data.breakdown) state.serverBreakdown = res.data.breakdown;
      setStatus(flagged ? `Flagged ${rawName} for review.` : `Attached ${rawName} permanently.`, false);
    } else {
      setStatus(res.error || 'Could not assign.', true);
    }
    render();
  }

  function setStatus(msg, isErr) {
    state.status = msg;
    state.statusErr = Boolean(isErr);
  }

  // --- Mount Floating Button & Panel ---
  const fab = document.createElement('button');
  fab.id = 'kiam-meet-fab';
  fab.type = 'button';
  fab.innerHTML = '<span class="kiam-dot"></span><span>KI AM Vote</span>';
  document.body.appendChild(fab);

  const panel = document.createElement('aside');
  panel.id = 'kiam-meet-panel';
  panel.hidden = true;
  document.body.appendChild(panel);

  fab.addEventListener('click', () => {
    state.open = !state.open;
    panel.hidden = !state.open;
    if (state.open) {
      render();
      bootstrap(true);
    }
  });

  function currentVoteObj() {
    return state.activeVotes.find((v) => v.id === state.selectedVoteId) || null;
  }

  function rosterOptionsHtml(selectedId) {
    return '<option value="">Attach KI member…</option>' + state.roster.map((m) =>
      `<option value="${m.user_id}"${m.user_id === selectedId ? ' selected' : ''}>${escHtml(m.full_name)}${m.is_retired ? ' (retired)' : ''}</option>`
    ).join('');
  }

  function render() {
    const vote = currentVoteObj();
    const effective = computeEffectiveVotes();
    const counts = {
      buy: effective.filter((e) => e.choice === 'buy').length,
      watchlist: effective.filter((e) => e.choice === 'watchlist').length,
      not_interested: effective.filter((e) => e.choice === 'not_interested').length,
      neutral: effective.filter((e) => e.choice === 'neutral').length,
    };
    const serverCounts = (state.serverBreakdown && state.serverBreakdown.counts) || (vote && vote.counts) || null;
    const unassignedServer = (state.serverBreakdown && state.serverBreakdown.unassigned) || [];
    const unmatchedLocal = effective.filter((e) => !e.user_id);

    const featuredHtml = state.featured.map((f) => `
      <div class="kiam-glow-bar">
        <div>
          <small>${f.is_today ? "Today's analysis" : 'Next · ' + escHtml(f.date_label)}</small>
          <strong>${escHtml(f.company_name)}</strong>
        </div>
        ${f.active_proposal_id
          ? `<button type="button" class="kiam-btn primary mini" data-select-vote="${f.active_proposal_id}">Use live</button>`
          : `<button type="button" class="kiam-btn primary mini" data-start-analysis="${f.analysis_id}">▶ Start vote</button>`}
      </div>
    `).join('');

    const activeVoteOptions = state.activeVotes.map((v) =>
      `<option value="${v.id}"${v.id === state.selectedVoteId ? ' selected' : ''}>${escHtml(v.company_name)} (${escHtml(v.ticker)})</option>`
    ).join('');

    const pastOptions = state.pastAnalyses.map((a) =>
      `<option value="${a.analysis_id}">${escHtml(a.company_name)}${a.ticker ? ' (' + escHtml(a.ticker) + ')' : ''} · ${escHtml(a.date_label)}</option>`
    ).join('');

    const overlapHtml = state.overrides.length
      ? `<div class="kiam-alert"><strong>Overrides applied (no overlap):</strong> ${state.overrides.map((o) => `${escHtml(o.name)}: ${o.from} → ${o.to}`).join(', ')}</div>`
      : '';

    const needsAttention = [];
    const seenUn = new Set();
    unassignedServer.forEach((u) => {
      const k = personKey({ name: u.raw_name, email: u.raw_email });
      seenUn.add(k);
      needsAttention.push({
        unassigned_id: u.unassigned_id,
        name: u.raw_name,
        email: u.raw_email || '',
        choice: u.choice,
        suggested_user_id: u.suggested_user_id,
        flagged: u.status === 'flagged',
      });
    });
    unmatchedLocal.forEach((u) => {
      if (!seenUn.has(u.key)) {
        needsAttention.push({
          unassigned_id: null,
          name: u.name,
          email: u.email,
          choice: u.choice,
          suggested_user_id: null,
          flagged: u.flagged,
        });
      }
    });

    panel.innerHTML = `
      <div class="kiam-head">
        <strong>KI AM Meet Voter</strong>
        <div class="kiam-head-actions">
          <button type="button" class="kiam-icon-btn" data-refresh title="Reload roster & votes">↻</button>
          <button type="button" class="kiam-icon-btn" data-close title="Close">×</button>
        </div>
      </div>
      <div class="kiam-body">
        ${featuredHtml}
        <div class="kiam-section">
          <div class="kiam-between" style="margin-bottom:5px">
            <strong>Active vote</strong>
            ${vote && vote.share_url ? `<button type="button" class="kiam-btn mini" data-copy-share="${escHtml(vote.share_url)}">Copy voting link</button>` : ''}
          </div>
          <select class="kiam-select" data-vote-select>
            <option value="">— Select active vote —</option>
            ${activeVoteOptions}
          </select>
          <details style="margin-top:6px">
            <summary style="font-size:11px;color:#3d634b;cursor:pointer">+ Start vote on a past stock</summary>
            <div class="kiam-row" style="margin-top:5px">
              <select class="kiam-select" style="flex:1" data-past-select>
                <option value="">Choose past analysis…</option>
                ${pastOptions}
              </select>
              <button type="button" class="kiam-btn primary mini" data-start-past>Start</button>
            </div>
          </details>
        </div>

        <div class="kiam-rounds">
          <div class="kiam-round-card r-buy ${state.rounds.buy.length ? 'has-data' : ''}">
            <button type="button" class="kiam-round-btn" data-capture="buy:1">✋ 1. Vote Buy</button>
            <span class="kiam-count">${counts.buy}</span>
            <button type="button" class="kiam-recalc" data-recalc="buy:1" title="Recalculate Buy round">↻ Recalc</button>
          </div>
          <div class="kiam-round-card r-watchlist ${state.rounds.watchlist.length ? 'has-data' : ''}">
            <button type="button" class="kiam-round-btn" data-capture="watchlist:2">👀 2. Vote Watchlist</button>
            <span class="kiam-count">${counts.watchlist}</span>
            <button type="button" class="kiam-recalc" data-recalc="watchlist:2" title="Recalculate Watchlist round">↻ Recalc</button>
          </div>
          <div class="kiam-round-card r-not_interested ${state.rounds.not_interested.length ? 'has-data' : ''}">
            <button type="button" class="kiam-round-btn" data-capture="not_interested:3">✕ 3. Vote Not interested</button>
            <span class="kiam-count">${counts.not_interested}</span>
            <button type="button" class="kiam-recalc" data-recalc="not_interested:3" title="Recalculate Not interested round">↻ Recalc</button>
          </div>
          <div class="kiam-summary-strip">
            <span>Neutral (didn't vote): <strong>${counts.neutral}</strong> · Present: <strong>${state.attendees.length}</strong></span>
            ${serverCounts ? `<span>Server: B ${serverCounts.buy} · W ${serverCounts.watchlist} · P ${serverCounts.not_interested}</span>` : ''}
          </div>
        </div>

        ${overlapHtml}

        ${needsAttention.length ? `
        <div class="kiam-section">
          <strong style="color:#854d0e">Unmatched / Fix during meeting (${needsAttention.length})</strong>
          <ul class="kiam-people-list">
            ${needsAttention.map((u) => `
              <li class="unmatched" data-u-name="${escHtml(u.name)}" data-u-email="${escHtml(u.email)}" data-u-choice="${escHtml(u.choice)}" data-u-id="${u.unassigned_id || ''}">
                <div class="kiam-between">
                  <span><strong>${escHtml(u.name)}</strong> ${u.email ? `<small>(${escHtml(u.email)})</small>` : ''}</span>
                  <span class="kiam-chip ${escHtml(u.choice)}">${escHtml(u.choice.replace('_', ' '))}${u.flagged ? ' ⚑' : ''}</span>
                </div>
                <div class="kiam-assign-row">
                  <select data-assign-select>${rosterOptionsHtml(u.suggested_user_id)}</select>
                  <button type="button" class="kiam-btn primary mini" data-do-assign>Attach</button>
                  <button type="button" class="kiam-btn mini" data-do-flag title="Flag for later review">⚑</button>
                </div>
              </li>
            `).join('')}
          </ul>
        </div>
        ` : ''}

        ${effective.length ? `
        <details class="kiam-section">
          <summary style="cursor:pointer;font-weight:600">All captured participants (${effective.length})</summary>
          <ul class="kiam-people-list">
            ${effective.map((e) => `
              <li data-u-name="${escHtml(e.name)}" data-u-email="${escHtml(e.email)}" data-u-choice="${escHtml(e.choice)}" data-u-id="">
                <div class="kiam-between">
                  <span>${escHtml(e.matched_name || e.name)} ${e.overrode ? `<span class="kiam-chip overlap">was ${escHtml(e.overrode)}</span>` : ''}</span>
                  <span>
                    <span class="kiam-chip ${escHtml(e.choice)}">${escHtml(e.choice.replace('_', ' '))}</span>
                    <button type="button" class="kiam-btn mini" data-do-flag title="Flag wrong match" style="margin-left:3px;padding:1px 4px">⚑</button>
                  </span>
                </div>
              </li>
            `).join('')}
          </ul>
        </details>
        ` : ''}

        <div class="kiam-status${state.statusErr ? ' err' : ''}">${escHtml(state.status)}</div>
      </div>
    `;

    // Wire events
    panel.querySelector('[data-close]')?.addEventListener('click', () => { state.open = false; panel.hidden = true; });
    panel.querySelector('[data-refresh]')?.addEventListener('click', () => bootstrap(false));
    panel.querySelector('[data-vote-select]')?.addEventListener('change', (e) => {
      state.selectedVoteId = e.target.value ? Number(e.target.value) : null;
      state.rounds = { buy: [], watchlist: [], not_interested: [] };
      state.overrides = [];
      state.serverBreakdown = null;
      refreshSelectedVote();
      render();
    });
    panel.querySelectorAll('[data-select-vote]').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.selectedVoteId = Number(btn.dataset.selectVote);
        refreshSelectedVote();
        render();
      });
    });
    panel.querySelectorAll('[data-start-analysis]').forEach((btn) => {
      btn.addEventListener('click', () => startVoteFromExt({ analysis_id: Number(btn.dataset.startAnalysis), days: 14 }));
    });
    panel.querySelector('[data-start-past]')?.addEventListener('click', () => {
      const sel = panel.querySelector('[data-past-select]');
      if (sel && sel.value) startVoteFromExt({ analysis_id: Number(sel.value), days: 14 });
    });
    panel.querySelectorAll('[data-capture]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const [rk, rn] = btn.dataset.capture.split(':');
        captureRound(rk, Number(rn), false);
      });
    });
    panel.querySelectorAll('[data-recalc]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const [rk, rn] = btn.dataset.recalc.split(':');
        captureRound(rk, Number(rn), true);
      });
    });
    panel.querySelector('[data-copy-share]')?.addEventListener('click', async (e) => {
      const url = e.currentTarget.dataset.copyShare;
      try {
        await navigator.clipboard.writeText(url);
        setStatus('Shareable voting link copied — paste in Meet chat!', false);
      } catch (_) {
        window.prompt('Copy voting link:', url);
      }
      render();
    });
    panel.querySelectorAll('[data-do-assign]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const li = btn.closest('li');
        const sel = li.querySelector('[data-assign-select]');
        if (!sel || !sel.value) return;
        assignInline(li.dataset.uName, li.dataset.uEmail, li.dataset.uChoice, sel.value, li.dataset.uId || null, false);
      });
    });
    panel.querySelectorAll('[data-do-flag]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const li = btn.closest('li');
        assignInline(li.dataset.uName, li.dataset.uEmail, li.dataset.uChoice, null, li.dataset.uId || null, true);
      });
    });
  }
})();
