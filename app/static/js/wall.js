// Ideas wall: in-place voting, HTML previews and confirmations.
// Every form still works as a plain POST when this script does not run.
(function () {
    'use strict';

    function t(key, fallback) {
        var lang = window.LANG;
        return (key && lang && lang.texts && (lang.texts[lang.current] || {})[key]) || fallback;
    }

    document.addEventListener('submit', function (event) {
        var form = event.target;

        var question = form.hasAttribute('data-confirm-text') &&
            t(form.getAttribute('data-confirm-key'), form.getAttribute('data-confirm-text'));
        if (question && !window.confirm(question)) {
            event.preventDefault();
            return;
        }

        if (form.hasAttribute('data-comment-form') && window.fetch) {
            event.preventDefault();
            postComment(form);
            return;
        }

        if (!form.hasAttribute('data-vote-form') || !window.fetch) return;
        var button = event.submitter;
        if (!button || !button.value) return;
        event.preventDefault();

        var data = new FormData(form);
        data.set('value', button.value);
        var box = form.closest('[data-vote]');
        box.classList.add('is-busy');
        fetch(form.action, {
            method: 'POST',
            body: data,
            credentials: 'same-origin',
            headers: { 'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json' }
        }).then(function (r) {
            if (!r.ok) throw new Error(r.status);
            return r.json();
        }).then(function (json) {
            // The same idea can appear more than once (list and thread).
            document.querySelectorAll('[data-vote="' + box.getAttribute('data-vote') + '"]').forEach(function (el) {
                el.querySelector('[data-score]').textContent = json.score;
                var up = el.querySelector('.wf-up'), down = el.querySelector('.wf-down');
                up.classList.toggle('is-on', json.mine === 1);
                down.classList.toggle('is-on', json.mine === -1);
                up.setAttribute('aria-pressed', json.mine === 1 ? 'true' : 'false');
                down.setAttribute('aria-pressed', json.mine === -1 ? 'true' : 'false');
            });
        }).catch(function () {
            form.submit();   // fall back to the full-page round trip
        }).finally(function () {
            box.classList.remove('is-busy');
        });
    });

    // Comments post in place, in the list and in the thread.
    function postComment(form) {
        var field = form.querySelector('[name="content"]');
        var button = form.querySelector('[type="submit"]');
        var box = form.closest('[data-thread]') || form.closest('#comments');
        var error = box && box.querySelector('.wf-c-error');
        if (!field.value.trim()) return;
        button.disabled = true;
        if (error) error.hidden = true;
        fetch(form.action, {
            method: 'POST', body: new FormData(form), credentials: 'same-origin',
            headers: { 'X-Requested-With': 'XMLHttpRequest', 'Accept': 'application/json' }
        }).then(function (r) {
            if (!r.ok) throw new Error(r.status);
            return r.json();
        }).then(function (json) {
            var list = box.querySelector('[data-comment-list]');
            list.insertAdjacentHTML('beforeend', json.html);
            if (window.LANG && LANG.apply) { try { LANG.apply(); } catch (e) {} }
            var none = box.querySelector('.wf-none');
            if (none) none.remove();
            field.value = '';
            field.style.height = '';
            var card = form.closest('.wf-row') || document;
            card.querySelectorAll('[data-comment-count]').forEach(function (el) { el.textContent = json.count; });
        }).catch(function () {
            if (error) error.hidden = false;
        }).finally(function () {
            button.disabled = false;
        });
    }

    // The thread's reply box grows with its text.
    document.addEventListener('input', function (event) {
        var area = event.target.closest('.wf-reply textarea');
        if (!area) return;
        area.style.height = 'auto';
        area.style.height = Math.min(area.scrollHeight + 2, 400) + 'px';
    });

    // Edit and attach panels under the post.
    function showPanel(id) {
        document.querySelectorAll('.wf-panel').forEach(function (p) { p.classList.toggle('is-open', p.id === id); });
        var menu = document.querySelector('.wf-menu');
        if (menu) menu.open = false;
        var panel = id && document.getElementById(id);
        if (panel) {
            panel.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
            var first = panel.querySelector('input:not([type=hidden]), textarea');
            if (first) setTimeout(function () { first.focus(); }, 200);
        }
    }

    // HTML attachments load into their sandboxed frame only when asked.
    document.addEventListener('click', function (event) {
        var button = event.target.closest('[data-preview]');
        if (button) {
            var pane = document.getElementById('preview-' + button.getAttribute('data-preview'));
            var frame = pane.querySelector('iframe');
            if (!frame.src) frame.src = frame.getAttribute('data-src');
            pane.hidden = !pane.hidden;
            button.setAttribute('aria-expanded', pane.hidden ? 'false' : 'true');
            return;
        }
        var panelLink = event.target.closest('[data-panel]');
        if (panelLink) { event.preventDefault(); showPanel(panelLink.getAttribute('data-panel')); return; }
        if (event.target.closest('[data-panel-close]')) { event.preventDefault(); showPanel(null); return; }
        var copy = event.target.closest('[data-copy-link]');
        if (copy) {
            var url = copy.getAttribute('data-copy-link');
            var done = function () {
                var note = document.querySelector('[data-copied]');
                if (note) { note.hidden = false; setTimeout(function () { note.hidden = true; }, 2000); }
            };
            if (navigator.share && /Mobi|Android/i.test(navigator.userAgent)) {
                navigator.share({ url: url, title: document.title }).catch(function () {});
            } else if (navigator.clipboard) {
                navigator.clipboard.writeText(url).then(done, function () { window.prompt('', url); });
            } else {
                window.prompt('', url);
            }
            return;
        }
        var opener = event.target.closest('[data-open-composer]');
        if (opener) {
            var composer = document.getElementById('new-idea');
            if (composer) {
                event.preventDefault();
                composer.open = true;
                composer.scrollIntoView({ behavior: 'smooth', block: 'start' });
                var title = composer.querySelector('input[name="title"]');
                if (title) setTimeout(function () { title.focus(); }, 250);
            }
        }
    });

    // Ctrl/Cmd+Enter posts a comment.
    document.addEventListener('keydown', function (event) {
        if (event.key === 'Enter' && (event.metaKey || event.ctrlKey) && event.target.closest('.wf-reply')) {
            event.preventDefault();
            event.target.form.requestSubmit();
        }
    });

    // Opening the composer straight from a link to #new-idea.
    function openFromHash() {
        var c = location.hash === '#new-idea' && document.getElementById('new-idea');
        if (c) c.open = true;
    }
    openFromHash();
    window.addEventListener('hashchange', openFromHash);
    if (location.hash === '#edit' || location.hash === '#attach') showPanel(location.hash.slice(1));
})();
