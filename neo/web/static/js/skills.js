// Skills page progressive enhancement.
//
// The on/off toggle is a real <form> POST that works with JS disabled —
// this only marks the clicked button as loading during the round-trip so
// the card doesn't look frozen. Ships under the strict CSP (no inline
// handlers): all behaviour lives here, served same-origin.

document.addEventListener('submit', function (e) {
    var form = e.target;
    if (!form.matches || !form.matches('.skill-toggle-form')) return;
    var btn = form.querySelector('button[type="submit"]');
    if (btn) {
        btn.classList.add('is-loading');
        btn.setAttribute('aria-busy', 'true');
    }
}, true);
