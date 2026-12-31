/* Login/access-denied ambient orbs — jostle on pull.
 *
 * The page barely scrolls, so pulling it rubber-bands (overscroll bounce). We
 * hook that drag and nudge the orb layer in the drag direction; on release we
 * clear the transform and CSS springs it back with a slight overshoot — the
 * "balls" get jostled by the pull. Served as an external file because the page
 * CSP is `script-src 'self'` (no inline).
 *
 * Composes cleanly with the per-orb drift: the drift animates each `.orb`
 * child's transform; we translate the `.login-orbs` CONTAINER, so the two add
 * up instead of fighting.
 */
(function () {
  var orbs = document.querySelector('.login-orbs');
  if (!orbs) return;

  // Respect reduced-motion: no jostle for anyone who opted out.
  var reduce = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)');
  if (reduce && reduce.matches) return;

  var clamp = function (v, a, b) { return Math.max(a, Math.min(b, v)); };
  var set = function (x, y) { orbs.style.transform = 'translate(' + x + 'px, ' + y + 'px)'; };
  var release = function () {
    orbs.classList.remove('dragging');
    orbs.style.transform = ''; // -> springs back to translate(0,0) via CSS
  };

  // Touch drag (mobile rubber-band).
  var startX = 0, startY = 0, dragging = false;
  window.addEventListener('touchstart', function (e) {
    var t = e.touches[0]; if (!t) return;
    startX = t.clientX; startY = t.clientY;
    dragging = true;
    orbs.classList.add('dragging'); // 1:1 tracking while pulling
  }, { passive: true });

  window.addEventListener('touchmove', function (e) {
    if (!dragging) return;
    var t = e.touches[0]; if (!t) return;
    // Damped + capped so the orbs lag behind the pull rather than flying off.
    set(clamp((t.clientX - startX) * 0.16, -46, 46),
        clamp((t.clientY - startY) * 0.16, -64, 64));
  }, { passive: true });

  window.addEventListener('touchend', release, { passive: true });
  window.addEventListener('touchcancel', release, { passive: true });

  // Desktop: a wheel gesture gives a brief impulse, then springs back.
  var wheelTimer = null;
  window.addEventListener('wheel', function (e) {
    orbs.classList.remove('dragging');
    set(clamp(-e.deltaX * 0.22, -40, 40), clamp(-e.deltaY * 0.22, -52, 52));
    if (wheelTimer) clearTimeout(wheelTimer);
    wheelTimer = setTimeout(function () { orbs.style.transform = ''; }, 150);
  }, { passive: true });
})();
