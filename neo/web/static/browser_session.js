/* Live streamed-browser client. Draws CDP screencast JPEG frames onto a
   canvas and forwards taps + keystrokes back to the server, which dispatches
   them into a real headless Chromium. On "Save" the server reads the session
   cookies out of that browser and persists them. No secret ever reaches here.*/
(function () {
  "use strict";

  var body = document.body;
  var platform = body.getAttribute("data-platform");
  var canvas = document.getElementById("bs-canvas");
  var ctx = canvas.getContext("2d");
  var statusEl = document.getElementById("bs-status");
  var noteEl = document.getElementById("bs-note");
  var keys = document.getElementById("bs-keys");
  var saveBtn = document.getElementById("bs-save");
  var reloadBtn = document.getElementById("bs-reload");
  var navForm = document.getElementById("bs-nav");
  var backBtn = document.getElementById("bs-back");
  var fwdBtn = document.getElementById("bs-fwd");
  var histBtn = document.getElementById("bs-hist-btn");
  var histEl = document.getElementById("bs-hist");
  var urlInput = document.getElementById("bs-url");
  var navState = null;
  var closeBtn = document.getElementById("bs-close");
  var kbToggle = document.getElementById("bs-kb-toggle");
  var vaultBtn = document.getElementById("bs-vault-btn");
  var vaultBadge = document.getElementById("bs-vault-badge");
  var vaultBanner = document.getElementById("bs-vault-banner");
  var vaultPanel = document.getElementById("bs-vault-panel");
  var vaultCloseBtn = document.getElementById("bs-vault-close");
  var vaultSearch = document.getElementById("bs-vault-search");
  var vaultList = document.getElementById("bs-vault-list");
  var vaultNewToggle = document.getElementById("bs-vault-new-toggle");
  var vaultNewForm = document.getElementById("bs-vault-new-form");
  var vnLabel = document.getElementById("bs-vn-label");
  var vnUrl = document.getElementById("bs-vn-url");
  var vnUser = document.getElementById("bs-vn-user");
  var vnPass = document.getElementById("bs-vn-pass");
  var vnCancel = document.getElementById("bs-vn-cancel");
  var vaultNote = document.getElementById("bs-vault-note");

  var vw = 900, vh = 1400;
  var pressed = false;
  // stopped: a terminal refusal from the server (another window holds the
  // slot). Suppresses the auto-reconnect until the human taps Reload.
  var stopped = false;
  // Set by the "Open here instead" button only. One shot: cleared as soon as
  // it is spent, so no reconnect can ever carry it and start a slot war.
  var takeover = false;
  var pingTimer = null;
  // --- pinch zoom (the remote 900x1400 page is tiny on a
  // phone). TWO fingers = zoom/pan the view locally; ONE finger stays remote
  // input exactly as before. norm() reads the canvas's TRANSFORMED rect, so
  // tap coordinates stay correct at any zoom for free.
  var zoom = 1, panX = 0, panY = 0;
  var pointers = new Map();
  var pinch = null;
  // --- one finger: drag scrolls the REMOTE page, a tap clicks -------------
  // There was no way to scroll on a phone at all. One finger was a remote
  // mouse drag (which selects text, it does not scroll), two fingers zoom
  // the LOCAL canvas, and `wheel` only exists on a desktop pointer — with
  // touch-action:none on the canvas suppressing the browser's own scroll on
  // top of that. A login form below the fold was simply unreachable (the owner:
  // "you should also be able to scroll too, not just zoom").
  // A finger now behaves like a finger: drag scrolls, tap clicks. Holding
  // still first still starts a real press, so dragging a captcha slider —
  // the thing most likely to be in the way on Amazon — is not lost.
  var SLOP_PX = 8;     // movement before an undecided touch becomes a drag
  var HOLD_MS = 350;   // held still this long = press/drag, not scroll
  var touch = null;    // {id,x0,y0,x,y,mode:null|"scroll"|"press",timer}
  function cancelTouch() {
    if (!touch) { return; }
    clearTimeout(touch.timer);
    touch = null;
  }
  var img = new Image();
  var imgBusy = false;
  var pendingFrame = null;
  var ws;

  // action: {label, fn} renders a real button inside the status box. A
  // refusal that tells the user to go close a window on another device is
  // not actionable where they are standing; a button is.
  function setStatus(text, kind, action) {
    if (!text) { statusEl.classList.add("hidden"); return; }
    statusEl.textContent = text;
    statusEl.className = "bs-status" + (kind ? " " + kind : "");
    if (action) {
      var b = document.createElement("button");
      b.type = "button";
      b.className = "bs-status-action";
      b.textContent = action.label;
      b.addEventListener("click", action.fn);
      statusEl.appendChild(b);
    }
  }

  // Narration while the page is LIVE. setStatus owns the lifecycle states
  // (starting, connecting, saving, failed) and is allowed to sit in the
  // middle because nothing is interactive yet. A hand-back message is the
  // opposite case: the user is about to type into the page under it, so it
  // goes bottom-anchored, click-through, and clears itself.
  var noteTimer = null;
  function setNote(text) {
    if (!noteEl) { return; }
    clearTimeout(noteTimer);
    if (!text) { noteEl.classList.add("hidden"); return; }
    noteEl.textContent = text;
    noteEl.classList.remove("hidden");
    noteTimer = setTimeout(function () { noteEl.classList.add("hidden"); }, 9000);
  }

  // Where the browser actually is. "auto" does not settle until the connect
  // succeeds or falls back, so this is only knowable from the ready frame —
  // and the fallback (your Mac was unreachable, so this is the datacenter
  // browser) is the case worth saying out loud, because it is the one that
  // changes what the site sees.
  // "device" (the user's own Chrome over the desktop bridge) or "server"
  // (the VPS fallback). Read off the connection that was actually made, and
  // it decides whether the HTTP save fallback can do anything at all.
  var sessionWhere = null;
  function showWhere(where, device) {
    sessionWhere = where || null;
    var el = document.getElementById("bs-where");
    var hint = document.getElementById("bs-hint-where");
    if (!el) { return; }
    if (where === "device" && device) {
      el.textContent = "on " + device;
      el.className = "bs-where device";
      if (hint) hint.textContent = "This is Chrome on " + device + ".";
    } else if (where) {
      el.textContent = "on Neo's server";
      el.className = "bs-where server";
      if (hint) hint.textContent = "This is a browser on Neo's server, not your own machine.";
    } else {
      el.className = "bs-where hidden";
      return;
    }
  }

  // --- vault picker -------------------------------------------
  // Bitwarden/LastPass-style inline prompt, but the "fill" is Neo's OWN remote
  // automation: plaintext comes from the sanctioned /api/vault/{id}/reveal hop
  // (same same-origin session cookie as everything else on this page, never
  // the model), and typing it into the remote page rides the exact socket +
  // CDP path a human's own keystrokes already take (see "vault_fill" server-side).
  var vaultEntries = null;       // cached redacted list (logins only), or null until first load
  var vaultProvisioned = null;
  var currentUrl = "", currentHost = "";
  var bannerDismissedFor = null; // host the banner was dismissed for, so it doesn't pop right back

  function registrable(host) {
    var parts = String(host || "").toLowerCase().split(".").filter(function (p) { return p; });
    return parts.length >= 2 ? parts.slice(-2).join(".") : parts.join(".");
  }
  function hostOf(url) {
    try { return new URL(/^[a-z][a-z0-9+.-]*:\/\//i.test(url) ? url : ("https://" + url)).host; }
    catch (e) { return ""; }
  }
  // Site FAMILIES mirror web PaneVault.tsx: a Microsoft sign-in hops
  // login.microsoftonline.com <-> admin.microsoft.com <-> portal.azure.com, and
  // a vault entry saved for any of them must match on all of them.
  var FAMILIES = { microsoft: ["microsoftonline.com", "microsoft.com", "cloud.microsoft", "office.com",
    "office365.com", "microsoft365.com", "live.com", "azure.com", "windowsazure.com"] };
  var FAMILY_OF = {};
  Object.keys(FAMILIES).forEach(function (f) { FAMILIES[f].forEach(function (d) { FAMILY_OF[d] = f; }); });
  function familyOf(host) { var d = registrable(host); return d ? (FAMILY_OF[d] || d) : ""; }
  function plausibleUsername(u) {
    var v = String(u || "").trim();
    if (!v || /\s/.test(v)) return false;
    return v.indexOf("@") >= 0 || /^[\w.\-+\\]{1,64}$/.test(v);
  }
  // An authenticator with no usable login: offered as Code only.
  function totpOnly(e) { return !!e.has_totp && (e.has_password === false || !plausibleUsername(e.username)); }
  function canSignIn(e) { return !totpOnly(e) && plausibleUsername(e.username); }
  function matchesForHost(host) {
    var fam = familyOf(host);
    if (!fam || !vaultEntries) return [];
    var last = lastUsedFor(fam);
    return vaultEntries.filter(function (e) { return familyOf(hostOf(e.url || "")) === fam; })
      .sort(function (a, b) { return (b.id === last) - (a.id === last); });
  }
  function updateBadge(n) {
    if (!vaultBadge) return;
    if (n > 0) { vaultBadge.textContent = String(n); vaultBadge.classList.remove("hidden"); }
    else { vaultBadge.classList.add("hidden"); }
  }
  function panelOpen() { return !!(vaultPanel && !vaultPanel.classList.contains("hidden")); }
  function setVaultNote(text, kind) {
    if (!vaultNote) return;
    vaultNote.textContent = text || "";
    vaultNote.className = "bs-vault-note" + (kind ? " " + kind : "");
  }

  function loadVaultEntries(cb) {
    fetch("/api/vault", { credentials: "same-origin" }).then(function (r) {
      return r.json().then(function (data) { return { status: r.status, data: data || {} }; });
    }).then(function (res) {
      vaultProvisioned = res.status === 200 && !!res.data.provisioned;
      vaultEntries = vaultProvisioned
        ? (res.data.entries || []).filter(function (e) { return e.kind === "login"; })
        : [];
      if (vaultBtn) vaultBtn.classList.toggle("hidden", !vaultProvisioned);
      if (cb) cb();
      renderMatches();
    }).catch(function () {
      vaultProvisioned = false;
      if (vaultBtn) vaultBtn.classList.add("hidden");
    });
  }

  // --- copy username / password -----------------------------
  // The escape hatch when Fill can't place the text: copy, tap the field on
  // the remote page, and paste into "Tap here to type". iOS only honours a
  // clipboard write inside the tap's user activation, and the password has
  // to come from an async /reveal first — so the write is handed a PROMISE
  // via ClipboardItem (Safari resolves it while keeping the activation),
  // with writeText as the fallback everywhere else.
  function revealEntry(id) {
    return fetch("/api/vault/" + encodeURIComponent(id) + "/reveal", {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
    }).then(function (r) { return r.json(); }).then(function (data) {
      if (!data.ok || !data.entry) throw new Error(data.detail || data.error || "Couldn't read that entry.");
      return data.entry;
    });
  }
  function flash(text, kind) {
    if (panelOpen()) setVaultNote(text, kind); else setNote(text);
  }
  function copyText(valuePromise, what) {
    var ok = function () { flash(what + " copied. Tap the field, then paste into \"Tap here to type\".", "ok"); };
    var fail = function (err) {
      flash((err && err.message && err.message.indexOf("no ") === 0) ? err.message
        : ("Couldn't copy the " + what.toLowerCase() + " on this device."), "err");
    };
    var viaWriteText = function () {
      return valuePromise.then(function (v) { return navigator.clipboard.writeText(v); });
    };
    if (!navigator.clipboard) { fail(); return; }
    try {
      if (window.ClipboardItem && navigator.clipboard.write) {
        var item = new ClipboardItem({
          "text/plain": valuePromise.then(function (v) { return new Blob([v], { type: "text/plain" }); }),
        });
        navigator.clipboard.write([item]).then(ok, function () { viaWriteText().then(ok, fail); });
        return;
      }
    } catch (e) { /* fall through */ }
    viaWriteText().then(ok, fail);
  }
  function copyUsername(e) {
    copyText(Promise.resolve(e.username || "").then(function (v) {
      if (!v) throw new Error("no username saved on that entry.");
      return v;
    }), "Username");
  }
  function copyPassword(id) {
    copyText(revealEntry(id).then(function (e) {
      if (!e.password) throw new Error("no password saved on that entry.");
      return e.password;
    }), "Password");
  }
  function copyButtons(e) {
    var u = document.createElement("button");
    u.type = "button"; u.className = "bs-btn ghost bs-copy"; u.textContent = "Copy user";
    u.title = "Copy username";
    u.addEventListener("click", function (ev) { ev.stopPropagation(); copyUsername(e); });
    var p = document.createElement("button");
    p.type = "button"; p.className = "bs-btn ghost bs-copy"; p.textContent = "Copy pass";
    p.title = "Copy password";
    p.addEventListener("click", function (ev) { ev.stopPropagation(); copyPassword(e.id); });
    return [u, p];
  }

  function renderMatches() {
    if (!vaultBanner) return;
    var matches = matchesForHost(currentHost);
    updateBadge(matches.length);
    if (!vaultProvisioned || panelOpen() || !matches.length || currentHost === bannerDismissedFor) {
      vaultBanner.classList.add("hidden");
      return;
    }
    vaultBanner.innerHTML = "";
    var icon = document.createElement("span");
    icon.className = "bs-vb-icon"; icon.textContent = "🔑";
    var text = document.createElement("div"); text.className = "bs-vb-text";
    var strong = document.createElement("strong");
    strong.textContent = matches.length === 1
      ? ("Fill " + (matches[0].label || matches[0].username || "saved login"))
      : (matches.length + " saved logins for this site");
    var span = document.createElement("span");
    span.textContent = matches.length === 1 ? (matches[0].username || "") : "Choose which one to use";
    text.appendChild(strong); text.appendChild(span);
    var actions = document.createElement("div"); actions.className = "bs-vb-actions";
    var fillBtn = document.createElement("button");
    fillBtn.type = "button"; fillBtn.className = "bs-btn primary";
    var best = null;
    for (var i = 0; i < matches.length; i++) { if (canSignIn(matches[i])) { best = matches[i]; break; } }
    if (best) {
      strong.textContent = "Sign in as " + best.username;
      span.textContent = matches.length > 1 ? (best.label || "") + " · " + matches.length + " saved for this site" : (best.label || "");
    }
    fillBtn.textContent = best ? "Sign in" : (matches.length === 1 ? "Fill" : "Choose");
    fillBtn.addEventListener("click", function () {
      if (best) signInEntry(best);
      else if (matches.length === 1) fillEntry(matches[0].id); else openVaultPanel();
    });
    var browseBtn = document.createElement("button");
    browseBtn.type = "button"; browseBtn.className = "bs-btn ghost";
    browseBtn.textContent = best ? "Other" : "Browse";
    browseBtn.addEventListener("click", function () { openVaultPanel(); });
    var dismissBtn = document.createElement("button");
    dismissBtn.type = "button"; dismissBtn.className = "bs-vault-x";
    dismissBtn.setAttribute("aria-label", "Dismiss");
    dismissBtn.textContent = "✕";
    dismissBtn.addEventListener("click", function () {
      bannerDismissedFor = currentHost;
      vaultBanner.classList.add("hidden");
    });
    actions.appendChild(fillBtn);
    if (!best && matches.length === 1) copyButtons(matches[0]).forEach(function (b) { actions.appendChild(b); });
    actions.appendChild(browseBtn); actions.appendChild(dismissBtn);
    vaultBanner.appendChild(icon); vaultBanner.appendChild(text); vaultBanner.appendChild(actions);
    vaultBanner.classList.remove("hidden");
  }

  function renderVaultList(query) {
    if (!vaultList) return;
    vaultList.innerHTML = "";
    var q = String(query || "").trim().toLowerCase();
    var matchIds = {};
    matchesForHost(currentHost).forEach(function (e) { matchIds[e.id] = true; });
    var entries = (vaultEntries || []).slice().sort(function (a, b) {
      return (matchIds[a.id] ? 0 : 1) - (matchIds[b.id] ? 0 : 1);
    });
    if (q) {
      entries = entries.filter(function (e) {
        return (e.label || "").toLowerCase().indexOf(q) !== -1 ||
          (e.username || "").toLowerCase().indexOf(q) !== -1 ||
          (e.url || "").toLowerCase().indexOf(q) !== -1;
      });
    }
    if (!entries.length) {
      var empty = document.createElement("div");
      empty.className = "bs-vault-empty";
      empty.textContent = !vaultProvisioned
        ? "No vault entries yet."
        : (q ? "No logins match that search." : "No saved logins yet.");
      vaultList.appendChild(empty);
      return;
    }
    entries.forEach(function (e) {
      var row = document.createElement("div"); row.className = "bs-vault-row";
      var icon = document.createElement("div"); icon.className = "bs-vr-icon"; icon.textContent = "🔑";
      var text = document.createElement("div"); text.className = "bs-vr-text";
      var label = document.createElement("span"); label.className = "bs-vr-label";
      label.textContent = e.label || e.url || "Untitled";
      var user = document.createElement("span"); user.className = "bs-vr-user";
      user.textContent = e.username || "";
      text.appendChild(label); text.appendChild(user);
      if (totpOnly(e)) user.textContent = "Authenticator code";
      row.appendChild(icon); row.appendChild(text);
      if (!totpOnly(e)) copyButtons(e).forEach(function (b) { row.appendChild(b); });
      if (canSignIn(e)) {
        var fillBtn = document.createElement("button");
        fillBtn.type = "button"; fillBtn.className = "bs-btn ghost"; fillBtn.textContent = "Fill";
        fillBtn.addEventListener("click", function () { fillEntry(e.id); });
        row.appendChild(fillBtn);
      }
      if (e.has_totp) {
        var codeBtn = document.createElement("button");
        codeBtn.type = "button"; codeBtn.className = "bs-btn " + (canSignIn(e) ? "ghost" : "primary");
        codeBtn.textContent = "Code"; codeBtn.title = "Type the live authenticator code";
        codeBtn.addEventListener("click", function () { sendCode(e); });
        row.appendChild(codeBtn);
      }
      if (canSignIn(e)) {
        var signBtn = document.createElement("button");
        signBtn.type = "button"; signBtn.className = "bs-btn primary"; signBtn.textContent = "Sign in";
        signBtn.title = "Username, password and authenticator code in one go";
        signBtn.addEventListener("click", function () { signInEntry(e); });
        row.appendChild(signBtn);
      }
      vaultList.appendChild(row);
    });
  }

  function openVaultPanel() {
    if (!vaultPanel) return;
    vaultBanner.classList.add("hidden");
    vaultPanel.classList.remove("hidden");
    if (vaultSearch) vaultSearch.value = "";
    if (vaultNewForm) vaultNewForm.classList.add("hidden");
    setVaultNote("");
    loadVaultEntries(function () { renderVaultList(""); });
  }
  function closeVaultPanel() {
    if (!vaultPanel) return;
    vaultPanel.classList.add("hidden");
    renderMatches();
  }
  if (vaultBtn) vaultBtn.addEventListener("click", openVaultPanel);
  if (vaultCloseBtn) vaultCloseBtn.addEventListener("click", closeVaultPanel);
  if (vaultSearch) vaultSearch.addEventListener("input", function () {
    renderVaultList(vaultSearch.value);
  });
  if (vaultNewToggle) vaultNewToggle.addEventListener("click", function () {
    vaultNewForm.classList.toggle("hidden");
    if (!vaultNewForm.classList.contains("hidden")) {
      vnLabel.value = ""; vnUrl.value = currentUrl || ""; vnUser.value = ""; vnPass.value = "";
      vnLabel.focus();
    }
  });
  if (vnCancel) vnCancel.addEventListener("click", function () {
    vaultNewForm.classList.add("hidden");
  });
  if (vaultNewForm) vaultNewForm.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var label = vnLabel.value.trim();
    if (!label) { setVaultNote("A label is required.", "err"); return; }
    setVaultNote("Saving…");
    fetch("/api/vault", {
      method: "POST", credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({
        kind: "login", label: label, url: vnUrl.value.trim(),
        username: vnUser.value.trim(), password: vnPass.value,
      }),
    }).then(function (r) { return r.json(); }).then(function (data) {
      if (!data.ok) { setVaultNote(data.error || "Couldn't save that entry.", "err"); return; }
      vaultNewForm.classList.add("hidden");
      var newId = data.entry && data.entry.id;
      loadVaultEntries(function () {
        renderVaultList(vaultSearch ? vaultSearch.value : "");
        if (newId) fillEntry(newId);
      });
    }).catch(function () { setVaultNote("Couldn't reach the vault.", "err"); });
  });

  // Plaintext never lands in a variable we hold onto past this one send —
  // it goes straight from the reveal response into the websocket message.
  function fillEntry(id) {
    setVaultNote("Filling…");
    revealEntry(id).then(function (e) {
      if (!ws || ws.readyState !== 1) {
        setVaultNote("The browser session isn't connected right now — reload and try again.", "err");
        return;
      }
      send({ t: "vault_fill", username: e.username || "", password: e.password || "" });
    }).catch(function (err) {
      setVaultNote((err && err.message) || "Couldn't reach the vault.", "err");
    });
  }

  // --- one-tap sign-in + authenticator code -----------------
  // The SAME server path the right pane uses (neo/web/vault_signin.py over
  // this socket): username -> Next -> password -> Sign in -> method chooser ->
  // code. When the page asks for the code the server sends otp_wanted; the
  // code is the /otp readout of the entry that signed in (or the only
  // authenticator for this site family). Plaintext still comes only from
  // the requester's own /reveal and /otp over this page's session.
  var signinEntry = null;
  var otpPending = false;
  var LAST_KEY = "neo.vault.lastUsed";
  function lastUsedFor(fam) {
    try { return (JSON.parse(localStorage.getItem(LAST_KEY) || "{}") || {})[fam] || ""; } catch (e) { return ""; }
  }
  function rememberLast(fam, id) {
    if (!fam) return;
    try {
      var m = JSON.parse(localStorage.getItem(LAST_KEY) || "{}") || {};
      m[fam] = id; localStorage.setItem(LAST_KEY, JSON.stringify(m));
    } catch (e) { /* not remembered */ }
  }
  function socketReady() {
    if (ws && ws.readyState === 1) return true;
    flash("The browser session isn't connected right now. Reload and try again.", "err");
    return false;
  }
  function signInEntry(e) {
    if (!socketReady()) return;
    signinEntry = e;
    rememberLast(familyOf(currentHost) || familyOf(hostOf(e.url || "")), e.id);
    bannerDismissedFor = currentHost;
    closeVaultPanel();
    setNote("Signing in as " + (e.username || e.label || "saved login") + "…");
    revealEntry(e.id).then(function (full) {
      send({ t: "vault_signin", username: full.username || "", password: full.password || "" });
    }).catch(function (err) { setNote((err && err.message) || "Couldn't read that entry."); });
  }
  function fetchOtp(id) {
    return fetch("/api/vault/" + encodeURIComponent(id) + "/otp", { credentials: "same-origin" })
      .then(function (r) { return r.json(); }).then(function (d) {
        if (!d.ok || !d.code) throw new Error(d.detail || d.error || "Couldn't get a code.");
        return d;
      });
  }
  // Answer a pending otp_wanted, or (no sign-in running) type the code into
  // the focused field — the "Code" button.
  function sendCode(e) {
    var pending = otpPending; otpPending = false;
    if (!e) { if (pending) send({ t: "vault_otp", code: "" }); return; }
    fetchOtp(e.id).then(function (d) {
      if (pending) { send({ t: "vault_otp", code: d.code }); closeVaultPanel(); }
      else { send({ t: "txt", v: d.code }); flash("Code typed (good for " + d.expires_in + "s). Press Verify on the page.", "ok"); }
    }).catch(function (err) {
      if (pending) send({ t: "vault_otp", code: "" });
      flash((err && err.message) || "Couldn't get a code.", "err");
    });
  }
  function otpSource() {
    if (signinEntry && signinEntry.has_totp) return { entry: signinEntry };
    var fam = familyOf(currentHost) || (signinEntry ? familyOf(hostOf(signinEntry.url || "")) : "");
    var pool = (vaultEntries || []).filter(function (e) {
      return e.has_totp && fam && familyOf(hostOf(e.url || "")) === fam;
    });
    if (pool.length === 1) return { entry: pool[0] };
    if (pool.length > 1) return { choices: pool };
    return null;
  }
  function onOtpWanted() {
    otpPending = true;
    setNote("Getting your authenticator code…");
    var src = otpSource();
    if (!src) sendCode(null);
    else if (src.entry) sendCode(src.entry);
    else { openVaultPanel(); setVaultNote("Which authenticator? Tap Code on the right one.", "ok"); }
  }

  // --- back / forward / address bar / history ------------------------------
  // The server is the source of truth: it sends {t:"nav"} on every navigation
  // with the tab's history clipped to this session, and these controls only
  // ever ask it to move. Typing never gets clobbered by a nav update.
  function showUrl(u) {
    if (document.activeElement !== urlInput) urlInput.value = u || "";
  }
  function applyNav(st) {
    navState = st;
    backBtn.disabled = !st.can_back;
    fwdBtn.disabled = !st.can_fwd;
    showUrl(st.url);
    if (!histEl.classList.contains("hidden")) renderHistory();
  }
  function renderHistory() {
    histEl.textContent = "";
    var list = (navState && navState.entries) || [];
    if (!list.length) {
      var none = document.createElement("div");
      none.className = "bs-hist-empty";
      none.textContent = "No history yet.";
      histEl.appendChild(none);
      return;
    }
    // Newest first, like a long-press on a browser's back button.
    for (var i = list.length - 1; i >= 0; i--) {
      (function (e, isCur) {
        var row = document.createElement("button");
        row.type = "button";
        row.className = "bs-hist-row" + (isCur ? " current" : "");
        row.setAttribute("role", "option");
        row.setAttribute("aria-selected", isCur ? "true" : "false");
        var t = document.createElement("span");
        t.className = "bs-hist-title";
        t.textContent = e.title || hostOf(e.url) || e.url;
        var u = document.createElement("span");
        u.className = "bs-hist-url";
        u.textContent = e.url;
        row.appendChild(t); row.appendChild(u);
        row.addEventListener("click", function () {
          closeHistory();
          if (!isCur) send({ t: "history_go", id: e.id });
        });
        histEl.appendChild(row);
      })(list[i], i === navState.index);
    }
  }
  function closeHistory() {
    histEl.classList.add("hidden");
    histBtn.setAttribute("aria-expanded", "false");
  }
  histBtn.addEventListener("click", function () {
    if (!histEl.classList.contains("hidden")) { closeHistory(); return; }
    renderHistory();
    histEl.style.top = Math.round(navForm.getBoundingClientRect().bottom + 4) + "px";
    histEl.classList.remove("hidden");
    histBtn.setAttribute("aria-expanded", "true");
    send({ t: "nav" });
  });
  document.addEventListener("click", function (ev) {
    if (histEl.classList.contains("hidden")) return;
    if (histEl.contains(ev.target) || histBtn.contains(ev.target)) return;
    closeHistory();
  });
  backBtn.addEventListener("click", function () { closeHistory(); send({ t: "back" }); });
  fwdBtn.addEventListener("click", function () { closeHistory(); send({ t: "forward" }); });
  urlInput.addEventListener("focus", function () {
    closeHistory();
    setTimeout(function () { try { urlInput.select(); } catch (e) { /* iOS */ } }, 0);
  });
  urlInput.addEventListener("blur", function () {
    // Abandoned edit: snap back to where the remote tab really is.
    setTimeout(function () { showUrl((navState && navState.url) || currentUrl); }, 0);
  });
  urlInput.addEventListener("keydown", function (ev) {
    if (ev.key === "Escape") { urlInput.blur(); }
  });
  navForm.addEventListener("submit", function (ev) {
    ev.preventDefault();
    var v = urlInput.value.trim();
    if (!v) return;
    if (!ws || ws.readyState !== 1) {
      setNote("The browser isn't connected right now. Tap reload to reconnect.");
      return;
    }
    send({ t: "goto", url: v });
    urlInput.blur();
  });

  function setCurrentUrl(u) {
    showUrl(u);
    if (!u || u === currentUrl) return;
    currentUrl = u;
    currentHost = hostOf(u);
    if (vaultEntries === null) loadVaultEntries(); else renderMatches();
  }

  img.onload = function () {
    ctx.drawImage(img, 0, 0, vw, vh);
    imgBusy = false;
    if (pendingFrame) { var f = pendingFrame; pendingFrame = null; drawFrame(f); }
  };
  function drawFrame(data) {
    if (imgBusy) { pendingFrame = data; return; }
    imgBusy = true;
    img.src = "data:image/jpeg;base64," + data;
  }

  function send(obj) {
    if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj));
  }

  // --- save-to-vault prompts: the server detects a submitted
  // login / new password / authenticator setup and holds the secret; this
  // window only sees {id, action, host, username, label} and answers.
  var credBox = null;
  function credEl() {
    if (credBox) return credBox;
    credBox = document.createElement("div");
    credBox.className = "cred-prompt";
    credBox.setAttribute("role", "group");
    credBox.setAttribute("aria-label", "Save to vault");
    credBox.hidden = true;
    document.body.appendChild(credBox);
    return credBox;
  }
  function hideCred() { if (credBox) { credBox.hidden = true; credBox.textContent = ""; } }
  function credButton(label, primary, fn) {
    var b = document.createElement("button");
    b.type = "button";
    b.textContent = label;
    b.className = primary ? "cred-btn cred-primary" : "cred-btn";
    b.addEventListener("click", fn);
    return b;
  }
  function credText(o) {
    var who = o.username ? " for " + o.username : "";
    if (o.action === "update") return "Update the saved password" + who + " on " + (o.label || o.host) + "?";
    if (o.action === "totp") return "Save the authenticator key for " + (o.label || o.host) + " to the vault?";
    return o.new_password ? "Save your new password" + who + " on " + o.host + " to the vault?"
      : "Save this login" + who + " on " + o.host + " to the vault?";
  }
  function showCredOffer(o) {
    var el = credEl();
    el.textContent = "";
    var t = document.createElement("span");
    t.className = "cred-text";
    t.textContent = credText(o);
    el.appendChild(t);
    el.appendChild(credButton(o.action === "update" ? "Update" : "Save", true, function () {
      send({ t: "cred_reply", id: o.id, choice: "save" });
    }));
    el.appendChild(credButton("Never for this site", false, function () {
      send({ t: "cred_reply", id: o.id, choice: "never" });
    }));
    el.appendChild(credButton("Not now", false, function () {
      send({ t: "cred_reply", id: o.id, choice: "dismiss" }); hideCred();
    }));
    el.hidden = false;
  }
  function showCredSaved(r) {
    var text = "";
    if (!r.ok) {
      text = r.error === "vault_not_set_up" ? "The vault is not set up yet, so nothing was saved."
        : r.error === "bad_key" ? "That isn't an authenticator setup key."
        : r.error === "no_site" ? "Open the site first, then add its authenticator."
        : "That prompt expired. Submit the form again.";
    } else if (r.choice === "dismiss") {
      hideCred(); return;
    } else if (r.choice === "never") {
      text = "Won't ask again for " + (r.host || "this site") + " in this browser.";
    } else if (r.already) {
      text = "That authenticator is already in the vault.";
    } else if (r.action === "totp") {
      if (r.deferred) text = "The key will be saved with the login.";
      else text = (r.auto ? "Authenticator detected. " : "") + "Saved the key to " + (r.label || "the vault") +
        (r.filled_code ? " and typed the first code. Tap Verify on the page." : ". Neo can make its codes now.");
    } else {
      text = "Saved to the vault" + (r.label ? " as " + r.label : "") + (r.with_totp ? " with its authenticator" : "") + ".";
    }
    var el = credEl();
    el.textContent = "";
    var t = document.createElement("span");
    t.className = "cred-text";
    t.textContent = text;
    el.appendChild(t);
    if (r.undo && r.id) el.appendChild(credButton("Undo", false, function () { send({ t: "cred_undo", id: r.id }); }));
    el.appendChild(credButton("OK", false, hideCred));
    el.hidden = false;
  }
  function addAuthenticator() {
    var v = window.prompt("Paste the authenticator setup key (or otpauth:// link) this site shows:");
    if (v && v.trim()) send({ t: "cred_totp_add", value: v.trim() });
  }
  var addTotpBtn = document.getElementById("bs-vault-add-totp");
  if (addTotpBtn) addTotpBtn.addEventListener("click", addAuthenticator);

  // --- the thread's code card types through this window -------
  // Same protocol as web/src/lib/vaultCodeBus.ts (channel
  // "neo-vault-code"). The docked pane answers first; this pop-out waits a
  // beat and stands down if the pane claimed the request, so one tap never
  // types the code twice. The code comes from the viewer's own /otp readout.
  (function () {
    if (typeof BroadcastChannel === "undefined") return;
    var ch;
    try { ch = new BroadcastChannel("neo-vault-code"); } catch (e) { return; }
    var answered = {};
    ch.onmessage = function (ev) {
      var m = ev.data || {};
      if (m.kind === "ack" || m.kind === "claim") { answered[m.id] = 1; return; }
      if (m.kind !== "type" || !m.id || answered[m.id]) return;
      setTimeout(function () {
        if (answered[m.id]) return;
        answered[m.id] = 1;
        if (!ws || ws.readyState !== 1) {
          ch.postMessage({ kind: "ack", id: m.id, ok: false, note: "The browser window is not connected yet. Try again in a moment." });
          return;
        }
        ch.postMessage({ kind: "claim", id: m.id });
        fetch("/api/vault/" + encodeURIComponent(m.entryId) + "/otp", { credentials: "same-origin" })
          .then(function (r) { return r.json().then(function (d) { return { ok: r.ok, d: d }; }); })
          .then(function (res) {
            if (!res.ok || !res.d.code) {
              ch.postMessage({ kind: "ack", id: m.id, ok: false, note: (res.d && (res.d.detail || res.d.error)) || "Couldn't get a code." });
              return;
            }
            send({ t: "txt", v: res.d.code });
            ch.postMessage({ kind: "ack", id: m.id, ok: true, note: "Typed into the browser window." });
          })
          .catch(function () {
            ch.postMessage({ kind: "ack", id: m.id, ok: false, note: "Couldn't get a code." });
          });
      }, 300);
    };
  })();

  // --- pointer → mouse -----------------------------------------------------
  function normXY(cx, cy) {
    var r = canvas.getBoundingClientRect();
    var x = (cx - r.left) / r.width;
    var y = (cy - r.top) / r.height;
    return { nx: Math.max(0, Math.min(1, x)), ny: Math.max(0, Math.min(1, y)) };
  }
  function norm(ev) { return normXY(ev.clientX, ev.clientY); }
  // Screen px per REMOTE px, including pinch zoom (the rect already carries
  // the CSS transform). A swipe should move the page by the distance it
  // moved under the finger, which is only true if the delta is converted.
  function screenScale() {
    var r = canvas.getBoundingClientRect();
    return (vh && r.height) ? (r.height / vh) : 1;
  }
  function applyTransform() {
    canvas.style.transformOrigin = "0 0";
    canvas.style.transform =
      "translate(" + panX + "px," + panY + "px) scale(" + zoom + ")";
  }
  function clampPan() {
    var stage = document.getElementById("bs-stage");
    var baseW = canvas.offsetWidth, baseH = canvas.offsetHeight;
    var baseL = canvas.offsetLeft, baseT = canvas.offsetTop;
    // The stage itself can be scrolled (the canvas is taller than a phone
    // screen at zoom 1) — clamp against the VISIBLE window in content coords.
    var vx0 = stage.scrollLeft, vy0 = stage.scrollTop;
    var vx1 = vx0 + stage.clientWidth, vy1 = vy0 + stage.clientHeight;
    var minX = vx1 - (baseL + baseW * zoom), maxX = vx0 - baseL + 10;
    var minY = vy1 - (baseT + baseH * zoom), maxY = vy0 - baseT + 10;
    // Fits on an axis → flex layout already centers the canvas; pan 0.
    panX = minX > maxX ? 0 : Math.min(maxX, Math.max(minX, panX));
    panY = minY > maxY ? 0 : Math.min(maxY, Math.max(minY, panY));
  }
  function pinchDist(a, b) { var dx = a.x - b.x, dy = a.y - b.y; return Math.hypot(dx, dy); }
  function startPinch() {
    var pts = Array.from(pointers.values());
    pinch = {
      dist: pinchDist(pts[0], pts[1]),
      midX: (pts[0].x + pts[1].x) / 2, midY: (pts[0].y + pts[1].y) / 2,
      zoom0: zoom, panX0: panX, panY0: panY,
    };
  }
  function movePinch() {
    var pts = Array.from(pointers.values());
    if (pts.length < 2 || !pinch) return;
    var d = pinchDist(pts[0], pts[1]);
    var midX = (pts[0].x + pts[1].x) / 2, midY = (pts[0].y + pts[1].y) / 2;
    var z = Math.min(4, Math.max(1, pinch.zoom0 * (d / (pinch.dist || 1))));
    // Keep the content point under the gesture midpoint stationary, and let
    // a two-finger drag pan. Coordinates relative to the canvas's LAYOUT box.
    var baseL = canvas.offsetLeft, baseT = canvas.offsetTop;
    var stageEl = document.getElementById("bs-stage");
    var stage = stageEl.getBoundingClientRect();
    var sx = stageEl.scrollLeft, sy = stageEl.scrollTop;
    var m0x = pinch.midX - stage.left + sx - baseL, m0y = pinch.midY - stage.top + sy - baseT;
    var cx = (m0x - pinch.panX0) / pinch.zoom0, cy = (m0y - pinch.panY0) / pinch.zoom0;
    panX = (midX - stage.left + sx - baseL) - cx * z;
    panY = (midY - stage.top + sy - baseT) - cy * z;
    zoom = z;
    if (zoom < 1.02) {
      zoom = 1; panX = 0; panY = 0; // identity — never leave a residual pan
    } else {
      clampPan();
    }
    applyTransform();
  }

  function beginPress(cx, cy) {
    pressed = true;
    var n = normXY(cx, cy);
    send({ t: "m", a: "move", nx: n.nx, ny: n.ny });
    send({ t: "m", a: "down", nx: n.nx, ny: n.ny });
  }

  canvas.addEventListener("pointerdown", function (ev) {
    ev.preventDefault();
    pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
    if (pointers.size === 2) {
      // Second finger: this is a zoom gesture, not remote input — release
      // any in-flight remote press so the page doesn't see a stuck drag.
      cancelTouch();
      if (pressed) {
        pressed = false;
        var n0 = norm(ev);
        send({ t: "m", a: "up", nx: n0.nx, ny: n0.ny });
      }
      startPinch();
      return;
    }
    if (pointers.size > 2) return;
    if (ev.pointerType === "mouse") {
      // A mouse has a wheel for scrolling and a button that means press.
      // Nothing to disambiguate, so keep the immediate press: deferring it
      // would break click-drag (text selection, sliders) on the desktop.
      beginPress(ev.clientX, ev.clientY);
      return;
    }
    // Touch/pen: what this gesture MEANS isn't known yet. Decide on the
    // first real movement, or after a hold with no movement at all.
    touch = {
      id: ev.pointerId, x0: ev.clientX, y0: ev.clientY,
      x: ev.clientX, y: ev.clientY, mode: null, timer: null,
    };
    touch.timer = setTimeout(function () {
      if (!touch || touch.mode) { return; }
      touch.mode = "press";
      beginPress(touch.x, touch.y);
    }, HOLD_MS);
  });

  canvas.addEventListener("pointermove", function (ev) {
    if (pointers.has(ev.pointerId)) {
      pointers.set(ev.pointerId, { x: ev.clientX, y: ev.clientY });
    }
    if (pinch) { movePinch(); return; }
    if (touch && ev.pointerId === touch.id) {
      var dx = ev.clientX - touch.x, dy = ev.clientY - touch.y;
      touch.x = ev.clientX; touch.y = ev.clientY;
      if (!touch.mode) {
        if (Math.hypot(ev.clientX - touch.x0, ev.clientY - touch.y0) < SLOP_PX) {
          return;  // still inside the slop: could yet be a tap
        }
        clearTimeout(touch.timer);
        touch.mode = "scroll";
      }
      if (touch.mode === "scroll") {
        // Finger up = content up = wheel DOWN, so the delta is negated.
        var sc = screenScale();
        var n = normXY(ev.clientX, ev.clientY);
        send({ t: "wheel", nx: n.nx, ny: n.ny, dx: -dx / sc, dy: -dy / sc });
        return;
      }
      // mode "press": fall through and forward it as a remote drag.
    }
    if (!pressed) return;
    var n2 = norm(ev);
    send({ t: "m", a: "move", nx: n2.nx, ny: n2.ny });
  });

  function endPress(ev) {
    pointers.delete(ev.pointerId);
    if (pinch && pointers.size < 2) pinch = null;
    if (touch && ev.pointerId === touch.id) {
      var mode = touch.mode, tx = touch.x, ty = touch.y;
      cancelTouch();
      if (mode === null) {
        // Never moved, never held: a TAP. The whole click goes now. The
        // server answers {t:"kb"} off the mouse-UP, which was always sent
        // at this moment, so the keyboard behaviour is unchanged.
        var n = normXY(tx, ty);
        send({ t: "m", a: "move", nx: n.nx, ny: n.ny });
        send({ t: "m", a: "down", nx: n.nx, ny: n.ny });
        send({ t: "m", a: "up", nx: n.nx, ny: n.ny });
        return;
      }
      if (mode === "scroll") return;  // nothing was ever pressed remotely
    }
    if (!pressed) return;
    pressed = false;
    var n3 = norm(ev);
    send({ t: "m", a: "up", nx: n3.nx, ny: n3.ny });
    // The server checks what the tap focused and answers {t:"kb"} — the
    // keyboard rises only for an editable field, not on every tap.
  }
  canvas.addEventListener("pointerup", endPress);
  canvas.addEventListener("pointercancel", endPress);
  canvas.addEventListener("wheel", function (ev) {
    ev.preventDefault();
    var n = norm(ev);
    send({ t: "wheel", nx: n.nx, ny: n.ny, dx: ev.deltaX, dy: ev.deltaY });
  }, { passive: false });

  // --- keyboard ------------------------------------------------------------
  function focusKeys() {
    keys.value = "";
    keys.focus();
    kbToggle.classList.add("active");
  }
  kbToggle.addEventListener("click", focusKeys);

  var NAMED = { Enter: 1, Backspace: 1, Tab: 1, Escape: 1, Delete: 1,
    ArrowLeft: 1, ArrowRight: 1, ArrowUp: 1, ArrowDown: 1, Home: 1, End: 1 };
  keys.addEventListener("keydown", function (ev) {
    if (NAMED[ev.key]) {
      ev.preventDefault();
      send({ t: "key", k: ev.key });
    }
  });
  // Printable text (incl. iOS on-screen keyboard) arrives via input events.
  keys.addEventListener("input", function () {
    var v = keys.value;
    if (v) { send({ t: "txt", v: v }); keys.value = ""; }
  });

  // --- controls ------------------------------------------------------------
  // Save must NOT depend on the live socket. A sign-in is a long human errand
  // (Google sends you to your phone), so by the time anyone taps Save the
  // stream is often already dead — and this used to be a silent no-op that
  // still said "Saving your session…". The REST endpoint does
  // the same capture WITHOUT the stream: it reconnects to the user's Chrome
  // and reads the cookies itself. Socket if we have one, HTTP either way.
  var saveWatchdog = null;
  // The "are you signed in?" check on the server is a HEURISTIC (does the
  // warm URL bounce to a sign-in-looking URL?), and sites break it routinely:
  // some sites show a signed-in user a "verify" wall, and then every Save
  // would come back "not logged in" with no way past it. One refusal
  // is a useful warning; a second tap is a person telling us they can see the
  // page and we are wrong. Then we save.
  var forceNext = false;
  // A save is out over the socket and has not been answered yet. onclose
  // reads it: a stream that dies mid-save will never answer, and sitting out
  // the rest of the watchdog only adds dead seconds to that.
  var savePending = false;
  // The socket save is SLOW BY DESIGN: the server runs _logged_in_hint, which
  // navigates the platform's warm URL with a 20s timeout plus a 1.5s settle
  // before it can say anything. The watchdog was 10s, so it fired on a
  // perfectly healthy save and raced the real answer with an HTTP duplicate
  // (a member, connecting a CRM). Outlast the probe.
  var SAVE_WATCHDOG_MS = 35000;

  // Can the HTTP fallback actually do anything for THIS session? It works by
  // re-connecting to Chrome on a DEVICE OF THE USER'S and reading the cookies
  // out of it. On a VPS-hosted stream there is no such device: the cookies
  // live in a headless Chromium owned by this very socket, so the fallback
  // can only ever 409 no_device_available — which is how a teammate, who has never
  // installed the desktop app, was told to go start it. Wrong instruction,
  // and no way forward from it. Don't arm what cannot help.
  function canRestSave() { return sessionWhere !== "server"; }

  function streamDropped() {
    setStatus("Lost the connection to the browser on Neo's server before " +
      "the session could be read. Reconnecting — once the page is back, " +
      "finish signing in and tap Save again.", "err");
  }

  function restSave() {
    savePending = false;
    if (!canRestSave()) { streamDropped(); return; }
    fetch("/api/browser-connect/" + encodeURIComponent(platform) + "/save", {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ force: forceNext })
    }).then(function (r) { return r.json(); }).then(function (msg) {
      applySaved(msg || {});
    }).catch(function () {
      // Don't name the desktop app unless this stream was actually running on
      // it. Telling someone who has never installed it to go check it is the
      // same dead end one layer down.
      setStatus(sessionWhere === "device"
        ? "Couldn't save the session — check the Neo app is running on " +
          "your computer, then tap Save again."
        : "Couldn't save the session — tap Save again.", "err");
    });
  }
  saveBtn.addEventListener("click", function () {
    setStatus("Saving your session…");
    if (ws && ws.readyState === 1) {
      send({ t: "save", force: forceNext });
      // The socket can die between the send and the answer. Don't leave the
      // user staring at "Saving…" — fall through to HTTP.
      savePending = true;
      clearTimeout(saveWatchdog);
      saveWatchdog = setTimeout(restSave, SAVE_WATCHDOG_MS);
    } else {
      restSave();
    }
  });
  reloadBtn.addEventListener("click", function () {
    // With a live socket this reloads the REMOTE page. With a dead one it is
    // the only control still on screen, so make it reconnect instead of
    // silently doing nothing — that is the button the "close the other tab,
    // then tap Retry" message points at.
    if (ws && ws.readyState === 1) { send({ t: "reload" }); return; }
    stopped = false;
    attempts = 0;
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    connect();
  });
  closeBtn.addEventListener("click", function () {
    // No in-page way out at all was the bug: this is
    // usually a plain tab, not one this script opened, so window.close()
    // is a no-op here per browser security rules — try it, then fall back
    // to a real navigation. Stop reconnecting first so a dropped socket
    // doesn't repaint "Connection dropped. Reconnecting…" into a tab that's
    // on its way out.
    stopped = true;
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
    if (ws) { try { ws.close(); } catch (e) { /* already closed */ } }
    window.close();
    var task = body.getAttribute("data-task");
    location.href = task ? "/app/tasks/" + encodeURIComponent(task) : "/app";
  });

  // --- websocket -----------------------------------------------------------
  function connect() {
    var proto = location.protocol === "https:" ? "wss" : "ws";
    var task = body.getAttribute("data-task") || "";
    var runtime = body.getAttribute("data-runtime") || "";
    // Connect-wizard session id: forwarded so the wizard that opened this
    // window can follow what happens in it (2FA asked for, captcha, saved).
    var cs = body.getAttribute("data-cs") || "";
    var qs = [];
    if (task) qs.push("task=" + encodeURIComponent(task));
    if (runtime) qs.push("runtime=" + encodeURIComponent(runtime));
    if (cs) qs.push("cs=" + encodeURIComponent(cs));
    // The pane's web link ("open on its own"): same tab, its own window.
    var webUrl = body.getAttribute("data-url") || "";
    if (webUrl) qs.push("url=" + encodeURIComponent(webUrl));
    if (takeover) { qs.push("takeover=1"); takeover = false; }
    ws = new WebSocket(proto + "://" + location.host + "/ws/browser-session/" + platform +
      (qs.length ? "?" + qs.join("&") : ""));
    ws.onopen = function () {
      setStatus("Connecting to the browser…");
      // A session the human is READING sends no input and may repaint no
      // frames, which would make the server read it as abandoned and let
      // another window take the slot. This beat is what says "still here".
      clearInterval(pingTimer);
      pingTimer = setInterval(function () { send({ t: "ping" }); }, 10000);
    };
    ws.onmessage = function (ev) {
      var msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.t === "ready") {
        attempts = 0;
        vw = msg.vw; vh = msg.vh;
        canvas.width = vw; canvas.height = vh;
        setStatus(null);
        showWhere(msg.where, msg.device);
        setCurrentUrl(msg.url || "");
      } else if (msg.t === "url") {
        setCurrentUrl(msg.url || "");
      } else if (msg.t === "nav") {
        applyNav(msg);
        setCurrentUrl(msg.url || "");
      } else if (msg.t === "nav_error") {
        setNote(msg.message || "Couldn't open that address.");
      } else if (msg.t === "signin_result") {
        setNote(msg.msg || (msg.ok === false ? "Sign-in stopped. Finish on the page." : ""));
        if (msg.stage === "done") signinEntry = null;
      } else if (msg.t === "otp_wanted") {
        onOtpWanted();
      } else if (msg.t === "cred_offer") {
        showCredOffer(msg);
      } else if (msg.t === "cred_saved") {
        showCredSaved(msg);
      } else if (msg.t === "cred_undone") {
        hideCred();
        if (!msg.ok) setNote("That undo expired.");
      } else if (msg.t === "fill_result") {
        if (msg.ok && msg.had_password && !msg.filled_password) {
          // Multi-step login: this page only asked for the username.
          closeVaultPanel();
          setNote("Username filled. Continue to the password page, then tap Fill again.");
        } else if (msg.ok) {
          bannerDismissedFor = currentHost;
          closeVaultPanel();
          setNote("Filled from the vault. Review it, then sign in.");
        } else {
          if (!panelOpen()) openVaultPanel();
          setVaultNote("Couldn't find a field to fill on this page. Use Copy user / Copy pass, " +
            "tap the field on the page, then paste into \"Tap here to type\".", "err");
        }
      } else if (msg.t === "frame") {
        drawFrame(msg.data);
      } else if (msg.t === "kb") {
        // Server verdict on the last tap: editable → raise the keyboard
        // (still within the tap's transient activation, so iOS honors the
        // focus); not editable → dismiss it, like tapping outside a field.
        if (msg.on) {
          focusKeys();
        } else if (document.activeElement === keys) {
          keys.blur();
          kbToggle.classList.remove("active");
        }
      } else if (msg.t === "state") {
        // The session narrating itself. Only the hand-back states are worth
        // saying out loud in THIS window — the wizard renders the rest.
        if (msg.state === "needs_human" && msg.message) setNote(msg.message);
      } else if (msg.t === "saved") {
        applySaved(msg);
      } else if (msg.t === "elsewhere") {
        // The same tab moved to the thread's side pane (P0b).
        // Don't reconnect and grab it back; Reload brings it here again.
        stopped = true;
        clearTimeout(reconnectTimer);
        reconnectTimer = null;
        setStatus(msg.msg || "This browser is open in another window now.");
        setNote("Tap reload to bring it back to this window.");
      } else if (msg.t === "busy") {
        if (msg.retry === false) {
          // A DIFFERENT live window of ours holds the slot. Retrying cannot
          // win that race — it just spins, which is exactly how the eviction
          // loop looked to the user. Say which window to close
          // and stop; Reload is the retry.
          stopped = true;
          clearTimeout(reconnectTimer);
          reconnectTimer = null;
          setStatus(msg.msg || "Another live browser session is open.", "err",
            msg.can_take_over ? {
              label: "Open here instead",
              fn: function () {
                // The window holding the slot is this same user's. Taking it
                // on a deliberate tap is safe where taking it automatically
                // was not: nothing retries with this flag, so there is no
                // second client to trade the slot with.
                takeover = true;
                stopped = false;
                attempts = 0;
                clearTimeout(reconnectTimer);
                reconnectTimer = null;
                setStatus("Taking the browser…");
                connect();
              }
            } : null);
        } else {
          // The old session is being torn down; the server hands the slot
          // back to its owner. Keep trying rather than dead-ending the user.
          setStatus("Reclaiming your session…");
          scheduleReconnect();
        }
      } else if (msg.t === "error") {
        lastError = msg.msg || "Something went wrong.";
        if (msg.retry === false) {
          // The server says retrying cannot help (missing component, no
          // computer to run on). Stop, and leave its words on screen instead
          // of "Connection dropped. Reconnecting…".
          stopped = true;
          clearTimeout(reconnectTimer);
          reconnectTimer = null;
        }
        setStatus(lastError, "err");
      }
    };
    ws.onclose = function () {
      clearInterval(pingTimer);
      pingTimer = null;
      if (!saveBtn.disabled && !stopped) scheduleReconnect();
      // A save was in flight on a socket that is now gone — it is never
      // getting an answer. Resolve it NOW (HTTP where that can work, the
      // honest stream-dropped line where it cannot) rather than making the
      // user watch "Saving your session…" until the watchdog expires. This
      // runs after scheduleReconnect so its message is the one left standing.
      if (savePending) {
        clearTimeout(saveWatchdog);
        saveWatchdog = null;
        restSave();
      }
    };
    ws.onerror = function () { /* onclose follows; it owns the retry */ };
  }

  function applySaved(msg) {
    clearTimeout(saveWatchdog);
    savePending = false;
    if (msg.ok) {
      setStatus(body.getAttribute("data-task")
        ? "Session saved — Neo is picking the task back up. You can close this tab."
        : "Session saved. You can close this tab — Neo can now act on " +
          (body.getAttribute("data-label") || "this account") + ".", "ok");
      saveBtn.disabled = true;
      // Flip the connect card to ✓ right away (it also re-checks on close).
      try {
        if (window.opener) {
          window.opener.postMessage({ type: "echo-connect-done" }, window.location.origin);
        }
      } catch (e) { /* cross-origin opener — the close poll covers it */ }
    } else if (msg.error === "no_device_available") {
      // canRestSave() should keep a VPS-hosted stream from ever reaching this
      // answer. Belt and braces: if it does, do not send someone who has no
      // desktop app off to start one — the sign-in is in a browser on Neo's
      // server and this window is the only thing that can save it.
      if (sessionWhere === "server") {
        setStatus("This sign-in is running in a browser on Neo's server, " +
          "not on a computer of yours, so it has to be saved from this " +
          "window. Tap Reload to reconnect, then tap Save again.", "err");
      } else if (sessionWhere === "device") {
        // "Mac" only in a Mac's own browser; an iPad also says Macintosh, but
        // it has a touch screen.
        var onMac = /Macintosh/.test(navigator.userAgent) && !(navigator.maxTouchPoints > 1);
        setStatus("No computer of yours is reachable — start the Neo app " +
          "on your " + (onMac ? "Mac" : "computer") + ", then tap Save again.", "err");
      } else {
        // We never got a ready frame, so we don't know where this stream was
        // going to run — and "your Mac" is an assumption about a user who may
        // have no device at all. The server's own detail says the true thing
        // (register one, or ask the owner to share theirs).
        setStatus(msg.detail || "Couldn't save the session — tap Reload to " +
          "reconnect, then tap Save again.", "err");
      }
    } else if (msg.error === "app_changed") {
      setStatus(msg.detail, "err");
    } else if (msg.error) {
      // A transport failure is NOT "you aren't signed in" — saying so sends
      // the user back to redo a sign-in that may already be finished.
      setStatus("Couldn't read the session from your browser. Leave the " +
        "sign-in open and tap Save again.", "err");
    } else if (msg.can_force && !forceNext) {
      // We could not TELL that the sign-in finished — that is not the same as
      // knowing it did not. Offer the override instead of a dead end.
      forceNext = true;
      saveBtn.textContent = "Save anyway";
      setStatus("Neo can't tell you're signed in — this page still looks " +
        "like a sign-in or verification step. If you are signed in, tap " +
        "Save anyway.", "err");
    } else if (forceNext) {
      // Forced and still refused: there is genuinely no session to keep.
      setStatus("There's no session in that browser yet. Sign in on your " +
        "computer, then tap Save anyway.", "err");
    } else {
      setStatus("Not logged in yet" +
        ((msg.missing || []).length ? " (missing: " + msg.missing.join(", ") + ")" : "") +
        ". Finish signing in, wait for your feed, then tap Save.", "err");
    }
  }

  // --- reconnect -----------------------------------------------------------
  // The session state lives in YOUR browser profile, not in this page, so a
  // dropped socket is recoverable: reconnecting re-attaches to the same tab,
  // mid-sign-in and all. Previously, the entire recovery story was a
  // one-line instruction to reload the page, which threw the sign-in away.
  var attempts = 0;
  var lastError = null;  // the server's last "error" text, shown over retries
  var MAX_ATTEMPTS = 20;
  var reconnectTimer = null;
  function scheduleReconnect() {
    if (saveBtn.disabled || reconnectTimer || stopped) return;
    if (attempts >= MAX_ATTEMPTS) {
      setStatus("Lost the connection and couldn't get it back. Reload the " +
        "page — your sign-in is still open in the browser on your computer.", "err");
      return;
    }
    var delay = Math.min(8000, 1000 * Math.pow(2, attempts));
    attempts += 1;
    // Keep the server's own reason visible while retrying; a generic
    // "Connection dropped" over it hid every real failure.
    setStatus(lastError ? lastError + " Retrying…" : "Connection dropped. Reconnecting…",
      lastError ? "err" : undefined);
    lastError = null;
    reconnectTimer = setTimeout(function () {
      reconnectTimer = null;
      connect();
    }, delay);
  }
  connect();
})();
