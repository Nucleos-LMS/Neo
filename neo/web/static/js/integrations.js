// Mark the clicked submit button as loading the moment the form
// submits, so the spinner appears immediately during the round-trip.
// Extracted from an inline <script> in integrations.html so the page
// can ship under a strict CSP (no 'unsafe-inline').
//
// Ticket: web-tech-debt-csp-and-ux-cleanup #3.

document.addEventListener('submit', function (e) {
    var form = e.target;
    if (!form.matches) return;
    if (!form.matches('.integration-action-form, .integration-kebab-menu form')) return;
    var btn = form.querySelector('button[type="submit"]');
    if (btn) btn.classList.add('is-loading');
}, true);
