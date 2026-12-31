// Per-task chat detail view behaviour (ticket web-task-chat-detail-view).
//
// Extracted from an inline <script> in task_detail.html so the page can
// ship under the strict CSP (script-src 'self'; no 'unsafe-inline') that
// test_vulcan_no_inline_scripts.py enforces. All state is read from
// data-* attributes on .task-detail, so this file needs no templating.
//
// Loaded with `defer`, so the DOM is fully parsed before this runs.
(function () {
    var root = document.querySelector('.task-detail');
    if (!root) return;
    var taskNumber = root.getAttribute('data-task-number');
    var lastId = parseInt(root.getAttribute('data-last-id') || '0', 10);
    var isLive = root.getAttribute('data-is-live') === '1';
    var messageList = document.getElementById('message-list');

    function renderMessage(m) {
        var li = document.createElement('li');
        li.className = 'msg';
        li.setAttribute('data-msg-id', m.id);
        li.setAttribute('data-kind', m.kind);
        var bubble = document.createElement('div');
        bubble.className = 'bubble';
        if (m.kind === 'tool_call') {
            li.classList.add('msg-tool');
            var details = document.createElement('details');
            details.className = 'tool-call';
            details.setAttribute('data-collapsed', '1');
            var summary = document.createElement('summary');
            summary.textContent = 'Neo called ' + (m.tool_name || '');
            details.appendChild(summary);
            li.appendChild(details);
        } else {
            li.classList.add('msg-' + (m.is_owner ? 'owner' : 'echo'));
            bubble.classList.add('bubble-' + (m.is_owner ? 'owner' : 'echo'));
            bubble.textContent = m.body || '';
            li.appendChild(bubble);
        }
        return li;
    }

    function poll() {
        fetch('/tasks/' + taskNumber + '/since/' + lastId, {
            credentials: 'same-origin',
            headers: {'Accept': 'application/json'},
        }).then(function (r) {
            if (!r.ok) return null;
            return r.json();
        }).then(function (data) {
            if (!data) return;
            (data.messages || []).forEach(function (m) {
                if (m.id > lastId) lastId = m.id;
                messageList.appendChild(renderMessage(m));
            });
            // Continue polling while the task is live; stop otherwise so
            // we're not hammering state.db on a long-idle thread.
            if (data.is_live) {
                window.setTimeout(poll, 2000);
            }
        }).catch(function () {
            // Network blip — retry in 5s rather than tight-loop.
            window.setTimeout(poll, 5000);
        });
    }

    if (isLive) {
        window.setTimeout(poll, 2000);
    }

    // Submit-on-Enter for mobile, Cmd/Ctrl+Enter on desktop.
    var composer = document.getElementById('composer');
    var input = document.getElementById('composer-body');
    if (input && composer) {
        input.addEventListener('keydown', function (e) {
            if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) {
                e.preventDefault();
                composer.requestSubmit();
            }
        });
    }

    // POST composer via fetch so we stay on the page; reply renders via
    // the next poll. Honors the engagement-gated push subscription
    // from base.html.
    if (composer) {
        composer.addEventListener('submit', function (e) {
            e.preventDefault();
            var body = (input.value || '').trim();
            if (!body) return;
            var fd = new FormData();
            fd.append('body', body);
            input.value = '';
            window.dispatchEvent(new CustomEvent('echo:engaged'));
            fetch(composer.action, {
                method: 'POST',
                credentials: 'same-origin',
                body: fd,
            }).then(function () {
                // Immediately bump lastId via a poll so the user's own
                // message round-trips back into the rendered list.
                poll();
            });
        });
    }

    // Draft cancel: hide the card client-side. Server-side cancel is
    // also fine but the user just doesn't want to see it anymore.
    document.querySelectorAll('[data-action="cancel"]').forEach(function (b) {
        b.addEventListener('click', function () {
            var card = b.closest('.msg');
            if (card) card.style.display = 'none';
        });
    });

    // Draft edit: copy body into the composer for editing.
    document.querySelectorAll('[data-action="edit"]').forEach(function (b) {
        b.addEventListener('click', function () {
            var card = b.closest('.msg');
            if (!card) return;
            var body = card.querySelector('.draft-body');
            if (body && input) {
                input.value = body.textContent.trim();
                input.focus();
            }
        });
    });
})();
