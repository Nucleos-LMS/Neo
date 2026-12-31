// /signup page. A file, not inline: the CSP is script-src 'self'.
  (function () {
    var err = document.getElementById('su-error');
    var ident = document.getElementById('su-id');
    function show(msg) { err.textContent = msg; err.hidden = !msg; }
    async function post(url, body) {
      var r = await fetch(url, {method: 'POST', credentials: 'same-origin',
        headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
      var j = {}; try { j = await r.json(); } catch (e) {}
      return {ok: r.ok, j: j};
    }
    document.getElementById('su-start').addEventListener('submit', async function (ev) {
      ev.preventDefault(); show('');
      var r = await post('/auth/code/start', {identifier: ident.value});
      if (!r.ok) { show(r.j.error || 'Something went wrong.'); return; }
      document.getElementById('su-sent').textContent =
        'We sent a code to ' + ident.value + '. It expires in 10 minutes.';
      document.getElementById('su-start').hidden = true;
      document.getElementById('su-verify').hidden = false;
      document.getElementById('su-code').focus();
    });
    document.getElementById('su-verify').addEventListener('submit', async function (ev) {
      ev.preventDefault(); show('');
      var r = await post('/auth/code/verify', {identifier: ident.value,
        code: document.getElementById('su-code').value});
      if (!r.ok) { show(r.j.error || 'Something went wrong.'); return; }
      window.location.assign(r.j.next || '/app/');
    });
  })();
