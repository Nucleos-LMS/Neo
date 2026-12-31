// bridge.html is written for a Mac; use Windows' words on Windows.
// A file, not inline: the server's CSP is script-src 'self'.
if (/Windows NT/.test(navigator.userAgent)) {
  document.getElementById('computer').textContent = 'PC';
  document.querySelectorAll('.dot-name').forEach((el) => { el.textContent = 'tray icon'; });
}
