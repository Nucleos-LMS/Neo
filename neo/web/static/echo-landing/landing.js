// Landing page: copy buttons for the install one-liners. External file because
// the web app CSP is script-src 'self' (inline handlers are blocked).
document.addEventListener('click', function (ev) {
  var btn = ev.target.closest && ev.target.closest('.copy-btn');
  if (!btn) return;
  var el = document.getElementById(btn.getAttribute('data-copy'));
  if (!el) return;
  var text = el.textContent.trim();
  // A page served without a known origin falls back to wherever it was loaded.
  if (text.indexOf(' /static/') !== -1) {
    text = text.replace(' /static/', ' ' + window.location.origin + '/static/');
    el.textContent = text;
  }
  var done = function () {
    var old = btn.textContent; btn.textContent = 'Copied';
    setTimeout(function () { btn.textContent = old; }, 1600);
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done, function () {});
  }
});

// Screens fade up once as they scroll into view. Without JS (or with reduced
// motion, see styles.css) they are simply visible.
(function () {
  var root = document.documentElement;
  if (!('IntersectionObserver' in window)) return;
  var io;
  try {
    io = new IntersectionObserver(function (entries) {
      entries.forEach(function (e) {
        if (e.isIntersecting) { e.target.classList.add('in'); io.unobserve(e.target); }
      });
    }, { rootMargin: '0px 0px -8% 0px' });
  } catch (err) { return; }
  // Hide-then-reveal only once the observer exists, so a failure leaves the
  // screens visible rather than stuck at opacity 0.
  root.classList.add('js');
  document.addEventListener('DOMContentLoaded', function () {
    document.querySelectorAll('.reveal').forEach(function (el) { io.observe(el); });
  });
})();
