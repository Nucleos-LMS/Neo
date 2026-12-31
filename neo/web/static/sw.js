// Neo service worker — ticket web-cross-platform-pwa-then-native.
//
// Caching strategy (per acceptance #5):
//   * STATIC assets (style, htmx, alpine, icons, manifest): cache-first
//     so an installed PWA opens instantly offline.
//   * HTML pages: network-first with a cache fallback so the owner always
//     sees fresh data when online, but a recent /tasks page still loads
//     when a phone loses signal in a tunnel.
//   * Offline fallback: when the network fails AND there's no cache
//     entry for the requested HTML page, the SW returns /offline.
//
// Security (per ticket constraints): we explicitly DO NOT cache anything
// that carries credential-looking headers. We also skip caching on POST/
// PUT/DELETE — only idempotent GETs land in the cache.
//
// Push: minimal payload shape — {title, body, url, tag}. The url is
// where notificationclick navigates the user, tag dedupes pile-ups
// (multiple "triage drafts ready" within the same hour replace, not
// stack).

// Bumped v1 → v2. Cache-first on /static/style.css meant
// every CSS fix shipped over the past 24h (mobile overflow, kebab
// state, CSP/Alpine) was invisible inside the installed PWA — the
// week-old style.css kept serving from cache. Bumping CACHE_NAME
// triggers the activate handler below to delete echo-v1 on next
// launch, forcing a re-fetch of the static assets.
//
// Whenever a static asset is updated in a way users need to SEE on
// their next launch (CSS, JS, manifest), bump this version. Once the
// asset pipeline carries content-hashed URLs we can drop this dance.
// Bumped v5 → v6. The site-preview (the owner's design review
// surface, served under /static/site-preview/) matched isStatic() and so
// got stale-while-revalidate — it served the OLD cached HTML/CSS on first
// paint and only updated on the *next* load. That forced manual ?v=N
// cache-buster query params on every reshare, and even those stopped
// working once the SW cached the busted URL. isPreview() now routes the
// preview through network-first so a plain link is always fresh.
// Bumped v6 → v7 with the /auth bypass below — OAuth connect
// taps were dying (nginx 502s + /offline mid-flow) because the SW's
// navigation fetch() can't reliably carry a 302-to-Google on iOS Safari.
// Bumped v7 → v8. The site-REDESIGN review surface (served
// under /static/site-redesign/, the newer sibling of site-preview) was
// NOT matched by isPreview(), so it fell into isStatic()'s stale-while-
// revalidate: the owner kept getting the OLD cached main.js/styles.css on every
// load and only the *next* load saw a fix. Multiple correct nav-dropdown
// fixes were invisible to him for exactly this reason. isPreview() now
// covers site-redesign too (network-first = always fresh), and this bump
// purges the poisoned v7 cache holding the stale redesign assets.
// Bumped v8 → v9. The React app shell (/app/ index.html) is
// network-first and cache.put's every ok response — but iOS Safari can satisfy
// the SW's fetch() from its own HTTP disk cache, so the shell (which names the
// content-hashed JS bundle) could go stale and pin an OLD bundle even after a
// deploy. the owner kept seeing a pre-fix bundle (X char counter, draft-card status)
// for exactly this reason. Two fixes: (1) the HTML nav fetch below now uses
// cache:'reload' to bypass the HTTP cache and always hit the network for the
// shell; (2) this bump purges the v8 cache holding any stale /app/ shell.
const CACHE_NAME = 'echo-v17'; // v17: drops saved desktop apps. v16: echo-512 is the designed robot (was a solid square). v15: push icon is the Neo mark (/app/echo-icon.png), not the near-black echo-192. v14: notification taps reuse the open app window (v13: bounded network-first shell)
// How long the network gets to produce the HTML shell before a cached copy
// is served instead. Long enough for any healthy connection to win (shell
// TTFB is ~40ms), short enough that a cellular stall is a blip, not 124s.
const SHELL_NETWORK_MS = 3500;
// (v11: purge stale world-tour assets)
const STATIC_ASSETS = [
  '/static/style.css',
  '/static/htmx.min.js',
  '/static/manifest.json',
  '/app/echo-icon.png',
  '/static/icons/echo-512.png',
  '/offline',
];

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(STATIC_ASSETS))
      .then(() => self.skipWaiting())
  );
});

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(
        keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k))
      )
    ).then(() => self.clients.claim())
  );
});

function isStatic(url) {
  return url.pathname.startsWith('/static/');
}

// The React app's build output. Vite gives every file a CONTENT HASH in its
// name (index-Sg6RRrsG.js), so the URL *is* the version: a new build produces
// new filenames and can never collide with these bytes. That makes them the
// one safe case for cache-first — the staleness that forced /static/ onto
// stale-while-revalidate is structurally impossible here.
//
// Previously, isStatic() only matched '/static/', which is the RETIRED
// Jinja UI's asset prefix, so the SW precached style.css and htmx while the
// thing users actually load — a 1.4 MB JS bundle — went through uncached, on
// top of nginx sending Cache-Control: no-cache for it.
//
// index.html and version.json are deliberately NOT here: they are how the app
// discovers that a new build exists, so they must always be revalidated.
function isHashedAppAsset(url) {
  return url.pathname.startsWith('/app/assets/');
}

// The design-review surface (site-preview) is a review surface, not an
// offline PWA asset. It must always show the freshest bytes, so it gets
// network-first (below) rather than the stale-while-revalidate that
// isStatic() would otherwise apply — SWR served stale preview
// JS/CSS and masked correct fixes. The same goes for other pages that are
// edited live.
function isPreview(url) {
  return url.pathname.startsWith('/static/site-preview/')
      || url.pathname.startsWith('/static/world-tour/');
}

function isHTML(req) {
  const accept = req.headers.get('accept') || '';
  return req.method === 'GET' && accept.includes('text/html');
}

self.addEventListener('fetch', (event) => {
  const req = event.request;
  if (req.method !== 'GET') return;  // never cache writes
  // Skip credential-bearing requests (per ticket constraint).
  if (req.headers.get('authorization')) return;
  // A page fetched early is never answered from here: Neo refuses those
  // (neo/web/early_load_guard.py).
  if (/prefetch|prerender/.test(req.headers.get('sec-purpose') || '')) return;
  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;  // same-origin only
  // OAuth/login flows must NEVER pass through the SW. A navigation request
  // has redirect:'manual'; fetch()ing a 302 that bounces to Google yields
  // an opaqueredirect that iOS Safari mishandles — connect taps got the
  // /offline fallback and aborted upstream connections surfaced as nginx
  // 502s. Let the browser drive these natively.
  if (url.pathname.startsWith('/auth/') || url.pathname === '/login') return;
  // API responses are data, never the app shell: a navigation to an
  // attachment /preview or /content must stream raw from the network —
  // the isHTML() branch below would cache the bytes and could answer a
  // flaky fetch with /offline instead of the file.
  if (url.pathname.startsWith('/api/')) return;
  // The desktop apps: about 100 MB each under names that never change. Saving
  // one here hands out the old app after an update, and fetch() hides from the
  // server that a person is waiting for the "Still downloading" page.
  if (url.pathname.startsWith('/static/desktop/')) return;

  if (isHashedAppAsset(url)) {
    // Cache-first, and populate on miss. Safe because the filename carries the
    // content hash (see isHashedAppAsset).
    event.respondWith(
      caches.match(req).then((hit) => hit || fetch(req).then((res) => {
        if (res.ok) {
          const clone = res.clone();
          caches.open(CACHE_NAME).then((c) => c.put(req, clone));
        }
        return res;
      }))
    );
    return;
  }

  if (isPreview(url)) {
    // Network-first: always fetch the freshest preview when online, fall
    // back to cache only when offline. No cache-buster query params needed.
    event.respondWith(
      fetch(req).then((res) => {
        if (res.ok) {
          const clone = res.clone();
          caches.open(CACHE_NAME).then((c) => c.put(req, clone));
        }
        return res;
      }).catch(() => caches.match(req))
    );
    return;
  }

  if (isStatic(url)) {
    // Stale-while-revalidate. Previously this was cache-first, which
    // meant any CSS/JS change shipped after a user's first visit was
    // invisible until CACHE_NAME bumped — every web app polish PR over
    // the past week died inside the user's SW cache. SWR fixes it:
    //   1. Serve the cached copy immediately (fast paint).
    //   2. Fetch fresh from the network in the background.
    //   3. Update the cache so the *next* load reads the new bytes.
    // Worst case is one-load lag after a deploy, which we accept; the
    // alternative (network-first) trades offline reliability for
    // freshness and we built this SW specifically for offline.
    event.respondWith(
      caches.open(CACHE_NAME).then((cache) =>
        cache.match(req).then((hit) => {
          const networkFetch = fetch(req).then((res) => {
            if (res.ok) cache.put(req, res.clone());
            return res;
          }).catch(() => hit);  // offline: fall back to cache hit
          return hit || networkFetch;
        })
      )
    );
    return;
  }

  if (isHTML(req)) {
    // cache:'reload' forces the shell fetch past the HTTP disk cache so the
    // network-first promise is real on iOS Safari (see the v9 note above) —
    // otherwise a stale shell can pin an old content-hashed JS bundle.
    //
    // BOUNDED network-first. The fetch had NO timeout, and a
    // navigation fetch on a flaky cellular link can stall for minutes before
    // the OS gives up — the owner measured a 124-SECOND load while a perfectly
    // good cached shell sat unused, because the .catch only fires when the
    // fetch finally dies. Now the network gets SHELL_NETWORK_MS to answer;
    // past that, if we hold a cached shell we serve it IMMEDIATELY and let
    // the fetch finish in the background purely to refresh the cache for
    // next time. Freshness still wins on any healthy connection; a stall
    // now costs at most a few seconds, not minutes. With no cached shell
    // (true first visit) we keep waiting on the network — there is nothing
    // better to show.
    event.respondWith((async () => {
      const cached = await caches.match(req);
      const network = fetch(req, { cache: 'reload' }).then((res) => {
        if (res.ok) {
          const clone = res.clone();
          caches.open(CACHE_NAME).then((c) => c.put(req, clone));
        }
        return res;
      });
      if (cached) {
        const timer = new Promise((resolve) =>
          setTimeout(() => resolve('timeout'), SHELL_NETWORK_MS));
        const winner = await Promise.race([network.catch(() => 'failed'), timer]);
        if (winner === 'timeout' || winner === 'failed') {
          network.catch(() => {}); // keep refreshing the cache in the background
          return cached;
        }
        return winner;
      }
      return network.catch(() =>
        caches.match('/offline').then((h) => h || Response.error()));
    })());
  }
});

// Web Push — payload is a JSON-encoded {title, body, url?, tag?}.
self.addEventListener('push', (event) => {
  let data = {};
  try { data = event.data ? event.data.json() : {}; } catch (_) {}
  const title = data.title || 'Neo';
  const options = {
    body: data.body || '',
    tag: data.tag,
    data: { url: data.url || '/' },
    icon: '/app/echo-icon.png',
    badge: '/app/echo-icon.png',
  };
  event.waitUntil(self.registration.showNotification(title, options));
});

self.addEventListener('notificationclick', (event) => {
  event.notification.close();
  const url = (event.notification.data && event.notification.data.url) || '/';
  event.waitUntil(
    self.clients.matchAll({ type: 'window', includeUncontrolled: true }).then((wins) => {
      for (const w of wins) {
        if (w.url.endsWith(url) && 'focus' in w) return w.focus();
      }
      // REUSE the app window that is already open — route it in
      // place — instead of openWindow(), which on iOS left a second copy of
      // the app running. Two copies both ran hands-free: both read aloud, a
      // barge stopped one, and the hidden one kept reading on the old thread.
      // An in-app navigation is a navigation by hand, so it also ends
      // hands-free (the thread page unmounts) by design.
      if (url.startsWith('/app')) {
        const app = wins.find((w) => {
          try { return new URL(w.url).pathname.startsWith('/app'); } catch (e) { return false; }
        });
        if (app) {
          app.postMessage({ type: 'neo-navigate', url });
          return 'focus' in app ? app.focus() : undefined;
        }
      }
      return self.clients.openWindow(url);
    })
  );
});
