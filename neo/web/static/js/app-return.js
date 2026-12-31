// The last step of a sign-in that belongs to the iPhone or iPad app
// (neo/web/native_auth.py). An iPad calls itself a Mac; a Mac has no touch
// screen. On a Mac a program can claim an address while it runs, so the page
// does not offer the button there.
(function () {
  var link = document.querySelector('[data-app-href]');
  if (!link) return;
  if (navigator.maxTouchPoints > 1) {
    link.href = link.dataset.appHref;
    link.hidden = false;
  } else {
    link.remove();
    document.querySelector('[data-elsewhere]').hidden = false;
  }
})();
