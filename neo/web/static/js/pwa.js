// PWA bootstrap: service-worker registration + install prompts + push
// subscription (engagement-gated).
//
// Extracted from an inline <script> in base.html so the web app can ship
// under a strict CSP (no 'unsafe-inline'). The original used
// `{% if user %}` to gate the push flow; this build gates on the
// `data-user-authed` attribute the template stamps on <body>.
//
// Acceptances pinned: web-cross-platform-pwa-then-native #5, #6,
// #7; web-tech-debt-csp-and-ux-cleanup #3.

(function () {
    var dismissedKey = 'echo-install-dismissed';
    var pushedKey = 'echo-push-prompted';

    function isStandalone() {
        return (window.matchMedia && window.matchMedia('(display-mode: standalone)').matches)
            || window.navigator.standalone === true;
    }
    function dismissed() {
        try { return localStorage.getItem(dismissedKey) === '1'; }
        catch (_) { return false; }
    }
    function dismiss() {
        try { localStorage.setItem(dismissedKey, '1'); } catch (_) {}
        var ios = document.getElementById('echo-install-ios');
        var android = document.getElementById('echo-install-android');
        if (ios) ios.setAttribute('hidden', '');
        if (android) android.setAttribute('hidden', '');
    }
    var dismissButtons = document.querySelectorAll(
        '.pwa-install [data-action="dismiss"]'
    );
    for (var i = 0; i < dismissButtons.length; i++) {
        dismissButtons[i].addEventListener('click', dismiss);
    }

    // ---- Service worker registration -----------------------------------
    if ('serviceWorker' in navigator) {
        window.addEventListener('load', function () {
            navigator.serviceWorker.register('/sw.js').catch(function (e) {
                console.warn('SW register failed', e);
            });
        });
    }

    // ---- Install prompts (don't fire if already installed/dismissed) ---
    if (!isStandalone() && !dismissed()) {
        // Android Chrome: capture beforeinstallprompt → show our own bar.
        var deferredPrompt = null;
        window.addEventListener('beforeinstallprompt', function (e) {
            e.preventDefault();
            deferredPrompt = e;
            var bar = document.getElementById('echo-install-android');
            if (bar) bar.removeAttribute('hidden');
        });
        var installBtn = document.querySelector(
            '#echo-install-android [data-action="install"]'
        );
        if (installBtn) {
            installBtn.addEventListener('click', function () {
                if (!deferredPrompt) return;
                deferredPrompt.prompt();
                deferredPrompt.userChoice.then(function (choice) {
                    if (choice && choice.outcome === 'accepted') dismiss();
                    deferredPrompt = null;
                });
            });
        }

        // iOS Safari: no native prompt API, so we show a tip banner.
        var ua = navigator.userAgent || '';
        var isIOS = /iPhone|iPad|iPod/i.test(ua) && !window.MSStream;
        var isSafari = /^((?!chrome|android).)*safari/i.test(ua);
        if (isIOS && isSafari) {
            var iosBar = document.getElementById('echo-install-ios');
            if (iosBar) iosBar.removeAttribute('hidden');
        }
    }

    // ---- Push subscription (engagement-gated, acceptance #7) -----------
    // We do NOT ask for permission on landing. Instead the page emits
    // an `echo:engaged` CustomEvent after a real user action; when we
    // see one we attempt the subscribe flow once per session. Only
    // wired up when the body carries data-user-authed (set by base.html
    // when a session user exists).
    var authed = document.body && document.body.dataset
        && document.body.dataset.userAuthed === '1';
    if (!authed) return;

    var promptedThisSession = false;
    function maybeSubscribePush() {
        if (promptedThisSession) return;
        promptedThisSession = true;
        try { if (sessionStorage.getItem(pushedKey)) return; } catch (_) {}
        try { sessionStorage.setItem(pushedKey, '1'); } catch (_) {}

        if (!('serviceWorker' in navigator) || !('PushManager' in window)) return;
        if (Notification.permission === 'denied') return;

        var permPromise = (Notification.permission === 'granted')
            ? Promise.resolve('granted')
            : Notification.requestPermission();

        permPromise.then(function (perm) {
            if (perm !== 'granted') return;
            navigator.serviceWorker.ready.then(function (reg) {
                reg.pushManager.getSubscription().then(function (existing) {
                    if (existing) return sendSub(existing);
                    reg.pushManager.subscribe({
                        userVisibleOnly: true,
                        // Server-supplied VAPID key would go here; we
                        // send the subscription regardless and the
                        // backend lets the bot pick the right key set
                        // at send time.
                    }).then(sendSub).catch(function () {});
                });
            });
        });
    }
    function sendSub(sub) {
        if (!sub) return;
        var j = sub.toJSON();
        fetch('/push/subscribe', {
            method: 'POST',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({
                endpoint: j.endpoint,
                keys: j.keys || {},
                ua: navigator.userAgent,
            }),
        }).catch(function () {});
    }
    window.addEventListener('echo:engaged', maybeSubscribePush);
})();
