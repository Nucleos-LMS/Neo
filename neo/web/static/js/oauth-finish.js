// Behaviour for the OAuth/connect "finish" page (neo/web/oauth_finish_page.py).
// Loaded from /static/ so it runs under the web app's CSP (script-src 'self'
// — no 'unsafe-inline'), unlike the inline <script> this
// replaces, which the CSP silently dropped (no postMessage, no window.close()).
(function () {
  "use strict";
  var root = document.querySelector("[data-finish-root]");
  if (!root) return;

  var slug = root.dataset.slug || "";
  var ok = root.dataset.ok === "1";
  var autoclose = root.dataset.autoclose === "1";
  var closingEl = document.querySelector("[data-finish-closing]");

  if (slug && window.opener) {
    try {
      window.opener.postMessage(
        { type: "echo-connect-done", slug: slug, ok: ok },
        window.location.origin
      );
    } catch (e) {
      // cross-origin opener — ignore
    }
  }

  if (autoclose) {
    if (closingEl) {
      closingEl.textContent = "This window will close itself…";
      closingEl.hidden = false;
    }
    setTimeout(function () {
      window.close();
      if (closingEl) {
        closingEl.textContent = "All set — you can close this window.";
      }
    }, 1200);
  }
})();
